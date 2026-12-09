import sys
import requests
import time
import json
import os
import uuid
import hmac
import copy
import threading
import random
import re
import difflib
import html
import zlib
import pyotp
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from bs4 import BeautifulSoup
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse, parse_qs

# 🛟 Python ডিফল্টে stdout buffer করে রাখে যদি সরাসরি টার্মিনালে না চলে (Render/Docker-এর মতো হোস্টিং এ ঠিক এই অবস্থা) —
# ফলে print() করা log সময়মতো (বা কখনোই) হোস্টিং-এর Logs ভিউয়ারে দেখা যায় না। Procfile-এ `python -u` থাকলেও লাগবে না,
# কিন্তু কোনো হোস্টিং সেটা উপেক্ষা করলে (বা Start Command আলাদা দিলে) এই লাইনটা safety net হিসেবে কাজ করবে।
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

# 📄 Hosts that give NO "Environment Variables" screen (e.g. Pterodactyl panels): put the settings in a file called  .env  next to this file, one per line:
#     BOT_TOKEN=123:ABC
#     OWNER_ID=123456789
# Real environment variables always win; the file only fills in what is missing. Never share or publish this file.
def _load_dotenv():
    try:
        base = os.path.dirname(os.path.abspath(__file__))
        for name in (".env", "bot.env", "config.env", "env.txt"):
            path = os.path.join(base, name)
            if not os.path.isfile(path):
                continue
            with open(path, encoding="utf-8-sig") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip().replace("export ", "").strip()
                    v = v.strip()
                    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                        v = v[1:-1]
                    if k and k not in os.environ:
                        os.environ[k] = v
            print(f"📄 Settings loaded from {name}")
            break
    except Exception as e:
        print(f"⚠️ could not read the .env file: {e}")


_load_dotenv()

# 🖥 Staff Console (Web Admin Dashboard, /admin) — এই ফাইল না থাকলে বা কোনো সমস্যা হলেও বট আগের মতোই চলবে।
# log capture এখানেই চালু হয় যাতে বটের শুরু থেকেই সব print dashboard-এর Logs পেজে দেখা যায়।
try:
    import staff_console
    staff_console.install_log_capture()
except Exception as _sc_err:
    staff_console = None
    print(f"⚠️ Staff Console load করা যায়নি (বট স্বাভাবিক চলবে): {_sc_err}")

# ==========================================
# Configuration (Token & Owner ID)
# ==========================================
# 🔒 Set these in your host's Environment Variables (Secrets), NEVER hardcode them here.
# BOT_TOKEN  -> your bot token from @BotFather
# OWNER_ID   -> your numeric Telegram user ID
TOKEN = os.environ.get("BOT_TOKEN", "8558364602:AAGxn_bjXnrQKOz4ws7LVPvz8Lnk2BJt7lw")
BASE_URL = f"https://api.telegram.org/bot{TOKEN}"
FILE_URL = f"https://api.telegram.org/file/bot{TOKEN}/"

OWNER_ID = int(os.environ.get("OWNER_ID", "8208774724"))
BOT_USERNAME = "trusted2nd_bot"
DB_FILE = "bot_data.json"

if not TOKEN or not OWNER_ID:
    print("❌ BOT_TOKEN and/or OWNER_ID environment variable is missing! Set them in your host's Secrets/Environment Variables before running the bot.")
    raise SystemExit(1)

# ==========================================
# 🌟 MongoDB Atlas (Permanent Cloud Storage)
# ==========================================
# Set this in your host's Environment Variables (Secrets), NEVER hardcode it here.
# Example: mongodb+srv://user:password@cluster0.xxxxx.mongodb.net/?retryWrites=true&w=majority
# ---------- early health server: the port is open from the first second (Render's health check) ----------
_EARLY = {"server": None, "ready": False}


class _EarlyHandler(BaseHTTPRequestHandler):
    timeout = 30

    def _dispatch(self):
        if _EARLY["ready"]:                              # the real handler (console, webhooks, ping) took over
            self.__class__ = KeepAliveHandler
            fn = getattr(self, "do_" + self.command, None)
            if fn:
                return fn()
        if self.command == "POST" and str(getattr(self, "path", "")).startswith("/panelhook/"):
            self.send_response(503)                      # still booting: tell the panel to retry instead of silently losing the OTP
            self.send_header("Retry-After", "10")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"Bot is starting..."
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_POST = do_HEAD = _dispatch

    def log_message(self, *a):
        pass


def start_early_health_server():
    port = int(os.environ.get("PORT") or os.environ.get("SERVER_PORT") or 8000)
    server = ThreadingHTTPServer(("0.0.0.0", port), _EarlyHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _EARLY["server"] = server
    print(f"🌐 Health server is up on port {port} (bot is still starting)")
    return server


if __name__ == "__main__":
    try:
        start_early_health_server()
    except Exception as _e:
        print(f"⚠️ Early health server failed: {_e}")

BUILD_ID = "2026-10-18-owner-fix-3"      # shown at the bot URL and in the startup log -> tells you which file is really deployed
print(f"🧩 Build: {BUILD_ID}")
MONGO_URI = os.environ.get("MONGO_URI", "")

mongo_client = None
mongo_db = None

# ---------- outbound bandwidth meter (approximate: request sizes before compression) ----------
BW = {"since": time.time(), "bytes": Counter(), "count": Counter()}


def bw_add(kind, n):
    try:
        BW["bytes"][kind] += int(n)
        BW["count"][kind] += 1
    except Exception:
        pass


def bw_snapshot():
    up = max(1.0, time.time() - BW["since"])
    out = []
    for kind in sorted(BW["bytes"], key=lambda k: -BW["bytes"][k]):
        b = BW["bytes"][kind]
        out.append({"kind": kind, "mb": round(b / 1048576, 2), "calls": BW["count"][kind], "mb_per_month": round(b / up * 2592000 / 1048576, 1)})
    return {"uptime_h": round(up / 3600, 2), "items": out, "total_mb": round(sum(BW["bytes"].values()) / 1048576, 2),
            "total_mb_per_month": round(sum(BW["bytes"].values()) / up * 2592000 / 1048576, 1)}


try:
    from pymongo import monitoring as _pm_monitoring
    import bson as _bson

    class _MongoBW(_pm_monitoring.CommandListener):
        _SKIP = {"ping", "hello", "isMaster", "ismaster", "saslStart", "saslContinue", "endSessions", "buildInfo"}

        def started(self, event):
            if event.command_name in self._SKIP:
                return
            try:
                bw_add("mongo (before compression)", len(_bson.encode(event.command)))
            except Exception:
                pass

        def succeeded(self, event): pass
        def failed(self, event): pass
except Exception:               # pymongo not installed -> no Mongo anyway
    class _MongoBW:
        pass

if MONGO_URI:
    _last_err = None
    for _attempt in range(6):
        try:
            from pymongo import MongoClient
            # compressors="zlib": everything sent to / received from Atlas is compressed on the wire (JSON-like data shrinks ~5-10x)
            # -> far less outbound bandwidth on Render (all traffic to the public internet is metered). Falls back silently if unsupported.
            mongo_client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000, compressors="zlib", event_listeners=[_MongoBW()])
            mongo_client.admin.command("ping")  # test connection immediately
            mongo_db = mongo_client["telegram_bot_db"]
            print("☁️ MongoDB Atlas Connected — data will persist permanently!")
            _last_err = None
            break
        except Exception as e:
            _last_err = e
            mongo_client = None
            mongo_db = None
            print(f"⚠️ MongoDB connection attempt {_attempt + 1}/6 failed: {e}")
            time.sleep(min(10, 2 * (_attempt + 1)))
    if _last_err is not None:
        if os.environ.get("ALLOW_LOCAL_FALLBACK") == "1":
            print("⚠️ ALLOW_LOCAL_FALLBACK=1 -> running on local JSON files only (data will NOT persist).")
        else:
            # Running now would start with EMPTY data (everyone looks like a new user, balances 0) - and could later overwrite the real data.
            # Stopping is the safe choice: your data stays untouched in MongoDB, fix the connection (Atlas Network Access 0.0.0.0/0, MONGO_URI) and redeploy.
            print("❌ FATAL: MONGO_URI is set but MongoDB is unreachable. Refusing to start with empty data. Your data is safe in MongoDB.")
            os._exit(3)
else:
    print("ℹ️ No MONGO_URI set — using local JSON files only (data may be lost on redeploy).")

_orig_session_send = requests.Session.send


def _metered_send(self, request, **kw):
    try:
        body = request.body
        size = len(request.method or "") + len(request.url or "") + sum(len(k) + len(str(v)) + 4 for k, v in request.headers.items())
        if body is not None and hasattr(body, "__len__"):
            size += len(body)
        host = (urlparse(request.url).hostname or "?")
        bw_add("telegram" if host.endswith("telegram.org") else "panels/other", size)
    except Exception:
        pass
    return _orig_session_send(self, request, **kw)


requests.Session.send = _metered_send

# keep-alive HTTP for the polling loops: one TLS handshake per thread+host instead of one per request (cookie-less, so behaviour is unchanged)
_poll_tl = threading.local()


def _poll_session():
    s = getattr(_poll_tl, "s", None)
    if s is None:
        from http.cookiejar import DefaultCookiePolicy
        from requests.adapters import HTTPAdapter
        s = requests.Session()
        s.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        s.mount("https://", HTTPAdapter(pool_connections=16, pool_maxsize=16))
        s.mount("http://", HTTPAdapter(pool_connections=16, pool_maxsize=16))
        _poll_tl.s = s
    return s


# 📶 Latency monitor: every real call is timed for free (no extra traffic); lat_probe() adds two tiny live checks on demand.
_LAT = {}
_LAT_LOCK = threading.Lock()
_LAT_PROBE = {"t": 0.0}
_APP_START = time.time()


def lat_record(name, ms, ok=True):
    try:
        with _LAT_LOCK:
            e = _LAT.get(name)
            if e is None:
                if len(_LAT) >= 40:            # never grow without limit
                    return
                e = _LAT[name] = {"hist": deque(maxlen=60), "err": 0, "n": 0, "t": 0.0}
            e["t"] = time.time()
            e["n"] += 1
            if ok:
                e["hist"].append(round(float(ms), 1))
            else:
                e["err"] += 1
    except Exception:
        pass


def lat_snapshot():
    """[{name, label, last, avg, min, max, n, err, age, hist}] - telegram and mongodb first."""
    out = []
    now = time.time()
    with _LAT_LOCK:
        for name, e in _LAT.items():
            h = list(e["hist"])
            if not h and not e["err"]:
                continue
            recent = h[-20:]
            if name == "telegram": label = "🤖 Telegram API"
            elif name == "mongo:ping": label = "🍃 MongoDB ping"
            elif name == "mongo:save": label = "🍃 MongoDB save"
            elif name == "monitor:cycle": label = "🔁 Panel check round (all panels)"
            elif name.startswith("panel:"): label = "📦 Panel total: " + name[6:]
            elif name.startswith("api:"): label = "🔌 " + name[4:]
            else: label = name
            out.append({"name": name, "label": label, "last": h[-1] if h else None,
                        "avg": round(sum(recent) / len(recent), 1) if recent else None,
                        "min": min(h) if h else None, "max": max(h) if h else None,
                        "n": e["n"], "err": e["err"], "age": int(now - e["t"]) if e["t"] else None, "hist": h})
    order = {"telegram": 0, "mongo:ping": 1, "mongo:save": 2, "monitor:cycle": 3}
    out.sort(key=lambda x: (order.get(x["name"], 9), x["name"]))
    return out


def lat_probe(min_gap=3.0):
    """Two tiny live checks (Telegram getMe + MongoDB ping). Rate-limited so nobody can spam them."""
    if time.time() - _LAT_PROBE["t"] < min_gap:
        return
    _LAT_PROBE["t"] = time.time()
    try:
        t0 = time.time()
        r = tg_session.post(f"{BASE_URL}/getMe", timeout=10)
        lat_record("telegram", (time.time() - t0) * 1000, ok=bool(r.ok))
    except Exception:
        lat_record("telegram", 0, ok=False)
    if mongo_client is not None:
        try:
            t0 = time.time()
            mongo_client.admin.command("ping")
            lat_record("mongo:ping", (time.time() - t0) * 1000)
        except Exception:
            lat_record("mongo:ping", 0, ok=False)


def lat_icon(ms):
    if ms is None: return "⚪"
    return "🟢" if ms < 250 else ("🟡" if ms < 700 else "🔴")


def lat_text():
    snap = lat_snapshot()
    up = int(time.time() - _APP_START)
    d, rem = divmod(up, 86400); hh, rem = divmod(rem, 3600); mm = rem // 60
    lines = ["📶 <b>Latency (live)</b>", "🟢 &lt;250 ms · 🟡 &lt;700 ms · 🔴 slower", ""]
    if not snap:
        lines.append("<i>No data yet - press Refresh.</i>")
    for e in snap:
        last = f"{e['last']:.0f} ms" if e["last"] is not None else "—"
        avg = f"{e['avg']:.0f}" if e["avg"] is not None else "—"
        mx = f"{e['max']:.0f}" if e["max"] is not None else "—"
        err = f" · ❌{e['err']}" if e["err"] else ""
        lines.append(f"{lat_icon(e['last'])} {html.escape(e['label'])}: <b>{last}</b> (avg {avg} · max {mx}){err}")
    lines.append("")
    lines.append(f"⏱ Uptime: {d}d {hh}h {mm}m")
    return "\n".join(lines)


def _lat_timed(fn, url, **kw):
    name = "api:" + (urlparse(url).netloc or "?")
    t0 = time.time()
    try:
        r = fn(url, **kw)
    except Exception:
        lat_record(name, 0, ok=False)
        raise
    lat_record(name, (time.time() - t0) * 1000, ok=(r.status_code < 500))
    return r


def poll_get(url, **kw):
    return _lat_timed(_poll_session().get, url, **kw)


def poll_post(url, **kw):
    return _lat_timed(_poll_session().post, url, **kw)


_DOC_SIZE = {}          # doc id -> number of entries when it was last loaded/saved (used by the anti-wipe guard)


def mongo_load_doc(doc_id, default, strict=False):
    """Load a document from MongoDB. Returns `default` if Mongo is off or the doc truly does not exist.
    strict=True (startup): a READ ERROR is retried and then stops the bot - it never silently becomes 'empty data'."""
    if mongo_db is None:
        return default
    for attempt in range(5 if strict else 1):
        try:
            doc = mongo_db["storage"].find_one({"_id": doc_id})
            if doc:
                doc.pop("_id", None)
                val = doc.get("data", default)
                try:
                    _DOC_SIZE[doc_id] = len(val)
                except Exception:
                    pass
                return val
            return default                       # Mongo answered: the document just doesn't exist yet (fresh install)
        except Exception as e:
            print(f"⚠️ Mongo load failed for {doc_id} (try {attempt + 1}): {e}")
            if strict and attempt < 4:
                time.sleep(2 * (attempt + 1))
    if strict:
        print(f"❌ FATAL: could not read '{doc_id}' from MongoDB. Refusing to start with empty data (your data is safe in MongoDB).")
        os._exit(3)
    return default

_WARNED = {}


def _warn_every(key, text, seconds=60):
    now = time.time()
    if now - _WARNED.get(key, 0) > seconds:
        _WARNED[key] = now
        print(text)


def mongo_save_doc(doc_id, data, force=False):
    """Save a document to MongoDB. No-op if Mongo is off. Returns True when the data was written (or Mongo is off)."""
    if mongo_db is None:
        return True
    if not force and not leader_ok():
        _warn_every("noleader", "⚠️ This instance is not the active one - skipping the Mongo write (the other instance owns the data).")
        return False
    if not force and doc_id in ("users_db", "users_list"):
        try:
            base, new = _DOC_SIZE.get(doc_id, 0), len(data)
            if base >= 20 and new < base * 0.5:       # balances/users never legitimately halve -> something is wrong, keep the old copy
                _warn_every("wipe_" + doc_id, f"🛑 Refused to overwrite '{doc_id}' ({base} entries) with only {new} entries - possible data loss prevented. "
                                              f"Check the bot; restore from Backups if needed.")
                return False
        except Exception:
            pass
    try:
        _t0 = time.time()
        mongo_db["storage"].update_one(
            {"_id": doc_id},
            {"$set": {"data": data}},
            upsert=True
        )
        lat_record("mongo:save", (time.time() - _t0) * 1000)
        try:
            _DOC_SIZE[doc_id] = len(data)
        except Exception:
            pass
        return True
    except Exception as e:
        _m = str(e).lower()
        if "too large" in _m or "exceeds" in _m or "16777216" in _m or "documenttoolarge" in type(e).__name__.lower():
            _warn_every("big_" + doc_id, f"🛑 '{doc_id}' is TOO BIG for one MongoDB document (16 MB limit) - saves are failing and after a restart the OLD copy comes back "
                                          f"(looks like data 'cut off'). Run Storage Cleanup / delete old batches now. Error: {e}", 300)
        print(f"⚠️ Mongo save failed for {doc_id}: {e}")
        return False

# ==========================================================
# SINGLE ACTIVE INSTANCE (leader lease in MongoDB)
# During a Render deploy the OLD and NEW instance run side by side for a while. Both would handle Telegram updates and OTPs and both
# would overwrite the same database with their own (different) memory = lost balances / lost uploads. The lease lets only ONE instance
# work: the new one waits (its health port is already open), the old one releases the lease on shutdown, then the new one LOADS THE
# LATEST DATA and starts.
# ==========================================================
INSTANCE_ID = f"{(os.environ.get('RENDER_INSTANCE_ID') or 'local')[:12]}-{uuid.uuid4().hex[:6]}"
LEASE_TTL = int(os.environ.get("LEASE_TTL", "45"))
LEASE_RENEW = max(3, LEASE_TTL // 4)
_LEADER = {"ok": mongo_db is None, "last_ok": time.time(), "holder": ""}


def leader_ok():
    return bool(_LEADER["ok"])


def _lease_try():
    """Take or renew the lease. Returns True when this instance owns it."""
    col = mongo_db["leases"]
    now = time.time()
    try:
        col.insert_one({"_id": "leader", "owner": INSTANCE_ID, "expires": now + LEASE_TTL, "since": now})
        return True
    except Exception as e:
        if not ("11000" in str(e) or "duplicate" in str(e).lower() or getattr(e, "code", None) == 11000):
            raise
    res = col.update_one({"_id": "leader", "$or": [{"owner": INSTANCE_ID}, {"expires": {"$lt": now}}]},
                         {"$set": {"owner": INSTANCE_ID, "expires": now + LEASE_TTL}})
    return getattr(res, "matched_count", 0) == 1


def _lease_holder():
    try:
        d = mongo_db["leases"].find_one({"_id": "leader"})
        return (d or {}).get("owner", "?")
    except Exception:
        return "?"


def release_lease():
    if mongo_db is None or not _LEADER["started"]:
        return
    try:
        mongo_db["leases"].update_one({"_id": "leader", "owner": INSTANCE_ID}, {"$set": {"expires": 0}})
    except Exception:
        pass
    _LEADER["ok"] = False


def _lease_lost(reason):
    _LEADER["ok"] = False
    print(f"🛑 Lost the leader lease ({reason}). Another instance owns the data now - stopping this one to avoid overwriting it.")
    os._exit(0)


def _lease_renew_loop():
    while True:
        time.sleep(LEASE_RENEW)
        if not _LEADER["ok"]:            # released on shutdown (or lost) - never take the lease back
            return
        try:
            if _lease_try():
                _LEADER["last_ok"] = time.time()
            else:
                _lease_lost("someone else took it")
        except Exception as e:
            if time.time() - _LEADER["last_ok"] > LEASE_TTL - 8:
                _lease_lost(f"cannot reach MongoDB: {e}")
            print(f"⚠️ lease renew failed (will retry): {e}")


_LEADER["started"] = False


def acquire_leadership():
    """Block until this instance is the only active one. No MongoDB = nothing to coordinate."""
    if mongo_db is None:
        return True
    waited, first = 0, True
    while True:
        try:
            if _lease_try():
                break
        except Exception as e:
            print(f"⚠️ lease check failed: {e}")
        if first:
            print(f"⏳ Another instance ({_lease_holder()}) is still active - waiting for it to finish (data stays safe)...")
            first = False
        waited += 2
        if waited > 900:
            print("❌ FATAL: waited 15 minutes for the previous instance. Exiting so Render restarts this one.")
            os._exit(4)
        time.sleep(2)
    _LEADER.update(ok=True, last_ok=time.time(), started=True, holder=INSTANCE_ID)
    threading.Thread(target=_lease_renew_loop, daemon=True).start()
    print(f"👑 This instance is now the active one ({INSTANCE_ID}). Loading the latest data...")
    return True


# ==========================================================
# BACKUPS (compressed snapshots of every database document, kept in MongoDB; restorable from the console)
# ==========================================================
BACKUP_DOCS = ("bot_data", "users_db", "withdrawals_db", "users_list")
BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP", "6"))


def backup_snapshot(reason="auto"):
    if mongo_db is None or not leader_ok():
        return 0
    stamp = time.strftime("%Y%m%d-%H%M%S")
    n = 0
    for doc in BACKUP_DOCS:
        try:
            d = mongo_db["storage"].find_one({"_id": doc})
            if not d or d.get("data") in (None, {}, []):
                continue
            raw = json.dumps(d["data"], separators=(",", ":"), default=str).encode()
            mongo_db["backups"].insert_one({"_id": f"{doc}@{stamp}-{reason}-{uuid.uuid4().hex[:4]}", "doc": doc, "ts": time.time(), "size": len(raw), "reason": reason, "z": zlib.compress(raw, 6)})
            n += 1
            old = sorted([(x.get("ts", 0), x["_id"]) for x in mongo_db["backups"].find({"doc": doc}, {"z": 0})], reverse=True)
            for _ts, _id in old[BACKUP_KEEP + 2:]:
                mongo_db["backups"].delete_one({"_id": _id})
        except Exception as e:
            print(f"⚠️ backup of {doc} failed: {e}")
    if n:
        print(f"💾 Backup snapshot saved ({n} documents, reason: {reason})")
    return n


def backup_list():
    if mongo_db is None:
        return []
    try:
        out = [{"id": d["_id"], "doc": d.get("doc"), "ts": d.get("ts", 0), "size": d.get("size", 0), "reason": d.get("reason", "")}
               for d in mongo_db["backups"].find({}, {"z": 0})]
    except Exception:
        return []
    return sorted(out, key=lambda x: -x["ts"])[:60]


def backup_restore(backup_id):
    """Put one snapshot back. A safety copy of the current data is taken first. Returns a short text."""
    d = mongo_db["backups"].find_one({"_id": backup_id}) if mongo_db is not None else None
    if not d:
        raise KeyError("backup not found")
    data = json.loads(zlib.decompress(d["z"]).decode())
    doc = d["doc"]
    backup_snapshot("pre-restore")
    if doc == "bot_data":
        global _db_timer
        with _db_sched_lock:
            t, _db_timer = _db_timer, None
        if t is not None:
            t.cancel()
        mongo_save_doc("bot_data", data, force=True)
        load_db()
        save_db()
    elif doc == "users_db":
        local_users_db.clear(); local_users_db.update(data)
        mongo_save_doc("users_db", local_users_db, force=True); _USERS_SAVER.flush(force=True)
    elif doc == "withdrawals_db":
        local_withdrawals_db.clear(); local_withdrawals_db.update(data)
        mongo_save_doc("withdrawals_db", local_withdrawals_db, force=True)
    elif doc == "users_list":
        all_known_users.clear(); all_known_users.update(str(x) for x in data)
        mongo_save_doc("users_list", list(all_known_users), force=True)
    return f"{doc} restored from {time.strftime('%Y-%m-%d %H:%M', time.localtime(d.get('ts', 0)))}"


def _backup_loop():
    time.sleep(90)
    while True:
        try:
            newest = max([b["ts"] for b in backup_list()] or [0])
            if time.time() - newest > 5 * 3600:
                backup_snapshot("auto")
        except Exception as e:
            print(f"⚠️ backup loop: {e}")
        time.sleep(3600)





def get_currency():
    """💱 Admin Panel থেকে সেট করা currency label (USDT / BDT / TK / যেকোনো কিছু) — সব জায়গায় ডাইনামিকভাবে ব্যবহার হয়।"""
    return bot_settings.get("currency", "USDT")


def get_num_req(source=None):
    """🔢 ইউজার একবারে কয়টা নাম্বার পাবে। source = 'nexa' / 'voltx' / 'yehub' হলে ওই source-এর আলাদা সংখ্যা (num_req_<source>)
    সেট করা থাকলে সেটা, নাহলে global num_req (Local batch যেটা ব্যবহার করে)। সবসময় কমপক্ষে ১।"""
    try:
        v = int(bot_settings.get(f"num_req_{source}", 0) or 0) if source else 0
    except (TypeError, ValueError):
        v = 0
    if v > 0:
        return v
    try:
        return max(1, int(bot_settings.get("num_req", 1)))
    except (TypeError, ValueError):
        return 1


def _country_name_from_iso(iso):
    """iso কোড থেকে premium_flags এ সংরক্ষিত দেশের নাম বের করে (যেমন 'BO' -> 'Bolivia')।"""
    if not iso:
        return None
    flags_db = bot_settings.get("premium_flags", {})
    for _, data in flags_db.items():
        if data.get("iso", "").upper() == str(iso).upper():
            return data.get("name", "").strip()
    return None


def _flag_from_country_name(name):
    """দেশের নাম থেকে flag emoji বের করে আনে (premium_flags এ নাম মিলিয়ে)।"""
    if not name:
        return "🌍"
    flags_db = bot_settings.get("premium_flags", {})
    name_norm = _norm_key(name)
    for data in flags_db.values():
        if _norm_key(data.get("name", "")) == name_norm:
            return data.get("char", "🌍")
    try:
        return at_flag_by_name(name)       # ১৯৫+ দেশের বিল্ট-ইন পতাকা
    except Exception:
        return "🌍"


def _format_country_display(country_name):
    """🇸🇳 Senegal এর মতো — প্রথম অক্ষর বড় হাতের বাকিটা ছোট, আর সামনে দেশের flag emoji বসিয়ে সুন্দর করে দেখায়।"""
    if not country_name:
        return country_name
    flag = _flag_from_country_name(country_name)
    return f"{flag} {country_name.title()}"


NUMBER_SOURCE_CAP = 30000

def _digits_key(n):
    return re.sub(r"\D", "", str(n))

def record_number_source(num, service, country):
    """🎯 ইউজারকে নাম্বার দেওয়ার মুহূর্তে মনে রাখে নাম্বারটা কোন Service + Country লিস্ট থেকে এসেছে।"""
    if not num or not service or not country:
        return
    k = _digits_key(num)
    if not k:
        return
    number_source_map.pop(k, None)
    number_source_map[k] = {"service": service, "country": country}
    if len(number_source_map) > NUMBER_SOURCE_CAP:  # পুরনো এন্ট্রি ছাঁটাই
        for old_k in list(number_source_map.keys())[:NUMBER_SOURCE_CAP // 10]:
            number_source_map.pop(old_k, None)

def lookup_number_source(num):
    return number_source_map.get(_digits_key(num))

def _mask_secret(secret):
    """🔒 API key/secret কখনো পুরোপুরি না দেখিয়ে মাঝেরটুকু ***-এ ঢেকে দেয় (এরর মেসেজ, লগ, UI — সব জায়গায় ব্যবহারের জন্য)।"""
    s = str(secret or "")
    if len(s) <= 8:
        return "*" * len(s) if s else ""
    return f"{s[:4]}{'*' * (len(s) - 8)}{s[-4:]}"


def _looks_like_html(text):
    t = str(text).strip().lower()
    return t.startswith("<!doctype") or t.startswith("<html") or "<title>" in t[:500]


def test_yehub_connection(getnum_url, api_key):
    """🧪 YEHUB/YESMS Test Connection — GET করে configured Get Number URL, header এ authkey (query তে না)।
    HTTP success/auth failure/invalid key/unauthorized/invalid endpoint/HTML login page/JSON/timeout/connection error — সব আলাদা করে চেনে।
    রিটার্ন: (ok: bool, message: str) — message এ কখনো পুরো API key দেখানো হয় না।"""
    if not getnum_url or not api_key:
        return False, f"{PEM['no']} <b>YEHUB:</b> Get Number URL আর API Key দুটোই লাগবে।"
    headers = {"authkey": api_key}
    try:
        res = requests.get(getnum_url, headers=headers, timeout=15)
    except requests.exceptions.Timeout:
        return False, f"{PEM['no']} <b>YEHUB Connection Timeout!</b>\nURL: <code>{html.escape(getnum_url)}</code>"
    except requests.exceptions.ConnectionError:
        return False, f"{PEM['no']} <b>YEHUB Connection Error!</b>\nURL/host ঠিক আছে কিনা চেক করুন: <code>{html.escape(getnum_url)}</code>"
    except Exception as e:
        return False, f"{PEM['no']} <b>YEHUB Error:</b> {html.escape(str(e)[:150])}"

    body = res.text or ""
    if _looks_like_html(body):
        return False, (f"{PEM['no']} <b>YEHUB API returned HTML/login page.</b>\n"
                        f"Check API URL and <code>authkey</code> header.\n"
                        f"সম্ভাব্য কারণ: ভুল endpoint URL, ভুল/মিসিং authkey header, অথবা website URL (API URL না) ব্যবহার হয়েছে।\n"
                        f"HTTP: {res.status_code}")
    if res.status_code in (401, 403):
        return False, f"{PEM['no']} <b>YEHUB Authentication Failed!</b> (HTTP {res.status_code})\nAPI Key ভুল বা মেয়াদ শেষ। Key: <code>{html.escape(_mask_secret(api_key))}</code>"
    if res.status_code == 404:
        return False, f"{PEM['no']} <b>YEHUB Invalid Endpoint!</b> (HTTP 404)\nURL: <code>{html.escape(getnum_url)}</code>"
    if res.status_code == 405:
        allowed = res.headers.get("Allow", "").strip()
        hint = f"\nSupported methods (server says): <code>{html.escape(allowed)}</code>" if allowed else "\nURL সঠিক কিনা, আর GET method-ই সঠিক কিনা যাচাই করুন — এই URL হয়তো POST-only, অথবা এটা আসলে Allocate URL।"
        return False, f"{PEM['no']} <b>YEHUB Method Not Allowed!</b> (HTTP 405)\nURL: <code>{html.escape(getnum_url)}</code>{hint}"
    if res.status_code == 429:
        return False, f"{PEM['no']} <b>YEHUB Rate Limited!</b> (HTTP 429) — কিছুক্ষণ পরে আবার চেষ্টা করুন।"
    if res.status_code >= 500:
        return False, f"{PEM['no']} <b>YEHUB Server Error!</b> (HTTP {res.status_code})"
    if res.status_code != 200:
        return False, f"{PEM['no']} <b>YEHUB Connection Failed!</b> HTTP {res.status_code}\n<code>{html.escape(body[:200])}</code>"

    try:
        data = res.json()
    except Exception:
        return False, (f"{PEM['no']} <b>YEHUB API did not return valid JSON.</b>\n"
                        f"Response preview: <code>{html.escape(body[:200])}</code>")

    return True, (f"{PEM['ok']} <b>YEHUB Connected!</b>\n\n"
                   f"HTTP: {res.status_code}\n"
                   f"Response preview:\n<code>{html.escape(json.dumps(data, ensure_ascii=False)[:300])}</code>")


def allocate_yehub_number(panel, range_id):
    """📞 YEHUB/YESMS নাম্বার allocate — POST করে configured Allocate URL, header এ authkey, body তে {"range_id": ...}।
    রিটার্ন: (ok: bool, number_or_none: str|None, error_msg: str|None)।
    ⚠️ YEHUB-এর আসল success response এ নাম্বার ঠিক কোন field-এ (number/phone/msisdn ইত্যাদি) আসে সেটা এখনো নিশ্চিত না —
    নিচের candidate field গুলো সবচেয়ে সম্ভাব্য নামে চেক করে; আসল response দিলে এটা নির্দিষ্ট করে ঠিক করে দেওয়া যাবে।"""
    allocate_url = (panel.get("allocate_url") or "").strip()
    api_key = (panel.get("api_key") or "").strip()
    if not allocate_url or not api_key or not range_id:
        return False, None, "YEHUB panel misconfigured (Allocate URL / API Key / Range ID missing)."
    headers = {"authkey": api_key, "Content-Type": "application/json"}
    try:
        res = requests.post(allocate_url, json={"range_id": str(range_id)}, headers=headers, timeout=20)
    except requests.exceptions.Timeout:
        return False, None, "YEHUB allocate request timed out."
    except requests.exceptions.ConnectionError:
        return False, None, "YEHUB allocate connection error."
    except Exception as e:
        return False, None, f"YEHUB allocate error: {str(e)[:150]}"

    if _looks_like_html(res.text or ""):
        return False, None, "YEHUB API returned HTML/login page. Check Allocate URL and authkey header."
    if res.status_code in (401, 403):
        return False, None, f"YEHUB authentication failed (HTTP {res.status_code})."
    if res.status_code == 404:
        return False, None, "YEHUB invalid Allocate URL (HTTP 404)."
    if res.status_code == 429:
        return False, None, "YEHUB rate limited (HTTP 429)."
    if res.status_code >= 500:
        return False, None, f"YEHUB server error (HTTP {res.status_code})."
    if res.status_code != 200:
        return False, None, f"YEHUB allocate failed (HTTP {res.status_code})."

    try:
        data = res.json()
    except Exception:
        return False, None, "YEHUB allocate: invalid JSON response."

    ok, num, err = parse_yehub_response(data, kind="allocate")
    return ok, num, err


def yehub_range_ids(cfg):
    """📚 একটা YEHUB Service+Country-র সব Range ID। 'range_id' = প্রধান (Telegram থেকে সেট হয়),
    'range_ids' = অতিরিক্ত range-এর list (Staff Console থেকে যোগ হয়)। পুরনো ডেটায় শুধু range_id থাকলেও কাজ করে।"""
    if not isinstance(cfg, dict):
        return []
    out = []
    for r in [cfg.get("range_id")] + list(cfg.get("range_ids") or []):
        r = str(r).strip() if r not in (None, "") else ""
        if r and r not in out:
            out.append(r)
    return out


# ==========================================================
# ➕➖ Range manager (Nexa / VoltX / YEHUB) — Telegram admin panel থেকে এক একটা করে range যোগ/বাদ দেওয়ার helper
# store কোড: "nx" = Nexa, "vx" = VoltX, "yh" = YEHUB
# ==========================================================
RANGE_STORES = {"nx": ("nexa_services", "Nexa"), "vx": ("voltx_services", "VoltX"), "yh": ("yehub_services", "YEHUB")}


def _rng_crc(cnt, rng):
    return format(zlib.crc32(f"{cnt}|{rng}".encode("utf-8")) & 0xFFFF, "04x")


def service_range_list(store, srv):
    """[(country, range), ...] — একটা service-এর সব range, country অনুযায়ী সাজানো (প্রতিবার একই ক্রম)।"""
    data = bot_settings.get(RANGE_STORES[store][0], {}).get(srv, {})
    out = []
    for cnt in sorted(data):
        rs = yehub_range_ids(data[cnt]) if store == "yh" else list(data[cnt] or [])
        for r in rs:
            out.append((cnt, str(r)))
    return out


def add_range_to(store, srv, cnt, rng):
    """একটা range যোগ করে। রিটার্ন: "added" | "exists"। Country না থাকলে তৈরি হয়।"""
    rng = str(rng).strip().lstrip("+") if store != "yh" else str(rng).strip()
    key = RANGE_STORES[store][0]
    svc = bot_settings.setdefault(key, {}).setdefault(srv, {})
    if store == "yh":
        cfg = svc.get(cnt)
        if not isinstance(cfg, dict) or not yehub_range_ids(cfg):
            svc[cnt] = {"range_id": rng, "enabled": cfg.get("enabled", True) if isinstance(cfg, dict) else True}
            save_db()
            return "added"
        if rng in yehub_range_ids(cfg):
            return "exists"
        cfg.setdefault("range_ids", []).append(rng)
    else:
        lst = svc.setdefault(cnt, [])
        if rng in lst:
            return "exists"
        lst.append(rng)
        if store == "nx":
            sc = bot_settings.setdefault("search_countries", [])
            if rng not in sc:
                sc.append(rng)
    save_db()
    return "added"


def remove_range_from(store, srv, cnt, rng):
    """একটা range বাদ দেয়। রিটার্ন: "removed" | "missing" | "last" (YEHUB-এ শেষ range বাদ দেওয়া যায় না — country delete করতে হবে)।"""
    key = RANGE_STORES[store][0]
    svc = bot_settings.get(key, {}).get(srv, {})
    if store == "yh":
        cfg = svc.get(cnt)
        ids = yehub_range_ids(cfg)
        if rng not in ids:
            return "missing"
        if len(ids) == 1:
            return "last"
        ids.remove(rng)
        cfg["range_id"] = ids[0]
        if len(ids) > 1:
            cfg["range_ids"] = ids[1:]
        else:
            cfg.pop("range_ids", None)
    else:
        lst = svc.get(cnt)
        if not isinstance(lst, list) or rng not in lst:
            return "missing"
        lst.remove(rng)
    save_db()
    return "removed"


def _ask_range_country(store, srv, rng, chat_id, msg_id):
    """📍 'Add Range' দিয়ে range নেওয়ার পর সেটা কোন country-তে যাবে তা বেছে নেওয়ার বাটন (আগের country গুলো + নতুন country)।"""
    cl = sorted(bot_settings.get(RANGE_STORES[store][0], {}).get(srv, {}).keys())[:60]
    temp_data[chat_id] = {"msg_id": msg_id, "rp": {"store": store, "srv": srv, "range": rng, "countries": cl}}
    user_states.pop(chat_id, None)
    kb = [[{"text": f"🌍 {c}", "callback_data": f"rp|||{store}|||{i}", "style": "primary"}] for i, c in enumerate(cl)]
    kb.append([{"text": "➕ New Country", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"rp|||{store}|||new", "style": "success"}])
    back = {"nx": f"nx_srv|||{srv}", "vx": f"vx_srv|||{srv}", "yh": f"yehub_srv|||{srv}"}[store]
    kb.append([{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": back, "style": "danger"}])
    edit_message(chat_id, msg_id, render_body_text(f"📍 <b>{srv}</b> → <code>{html.escape(rng)}</code>\n\nএই range কোন Country-তে যোগ হবে?"), reply_markup={"inline_keyboard": kb})


# ==========================================================
# MULTI PANEL - generic REST-API panel type.
# One panel type that can be configured from the bot (Admin Panel) or from the
# web console for ANY provider: pick a template (zenex / fastxotp / voltx_sms /
# stex_sms) or "custom", fill Base URL + API key, and optionally tweak endpoints.
# Ranges/services are stored per panel in bot_settings["multi_services"][pid].
# ==========================================================
MULTI_TYPE = "Multi Panel"

# (key, label, secret) - order is used by both the bot editor and the web console
MULTI_FIELDS = [
    ("base_url", "Base URL", False),
    ("api_key", "API Key", True),
    ("auth_header", "Auth Header Name", False),
    ("extra_headers", "Extra Headers (JSON)", False),
    ("getnum_method", "GetNum Method (POST/GET)", False),
    ("getnum_path", "GetNum Path", False),
    ("getnum_body", "GetNum Body (JSON; use {range} / {rid})", False),
    ("num_keys", "Number Keys in response", False),
    ("otp_path", "OTP Path", False),
    ("otp_list_keys", "OTP List Keys", False),
    ("otp_num_keys", "OTP Number Keys", False),
    ("otp_msg_keys", "OTP Message Keys", False),
    ("otp_id_keys", "OTP ID Keys", False),
    ("ranges_path", "Live Ranges Path (optional)", False),
    ("ranges_list_keys", "Live Ranges List Keys", False),
    ("traffic_path", "Live Traffic Feed Path (optional - counts hits per range)", False),
    ("traffic_list_keys", "Live Traffic List Keys", False),
    ("otp_cli_keys", "OTP Sender/Service Keys (optional)", False),
    ("webhook_secret", "Webhook Secret (part of the URL)", False),
    ("hook_num_keys", "Webhook: Number Keys", False),
    ("hook_msg_keys", "Webhook: Message Keys", False),
    ("hook_cli_keys", "Webhook: Sender/Service Keys", False),
    ("hook_id_keys", "Webhook: Unique-ID Keys", False),
]

MULTI_PRESETS = {
    "zenex": {
        "label": "Zenex",
        "base_url": "https://api.zenexnetwork.com", "auth_header": "mapikey",
        "getnum_method": "POST", "getnum_path": "/v1/getnum",
        "getnum_body": '{"range": "{range}", "is_national": false, "remove_plus": false}',
        "num_keys": "data.full_number,data.no_plus_number,data.copy,data.number,full_number,no_plus_number,copy,number",
        "otp_path": "/v1/numsuccess/info", "otp_list_keys": "data,data.otps,data.active,otps",
        "otp_num_keys": "number", "otp_msg_keys": "otp,sms,message", "otp_id_keys": "nid,otp_id,id",
        "ranges_path": "/v1/active-ranges", "ranges_list_keys": "data.active_ranges,active_ranges,data",
    },
    "fastxotp": {
        "label": "FastxOTP",
        "base_url": "https://fastxotp.com", "auth_header": "X-API-Key",
        "getnum_method": "POST", "getnum_path": "/api/getnum",
        "getnum_body": '{"range": "{range}", "is_national": false}',
        "num_keys": "data.full_number,data.no_plus_number,data.copy,data.number,full_number,no_plus_number,copy,number",
        "otp_path": "/api/otps", "otp_list_keys": "data,data.otps,otps",
        "otp_num_keys": "number", "otp_msg_keys": "message,sms,otp", "otp_id_keys": "otp_id,nid,id",
        "ranges_path": "/api/liveaccess", "ranges_list_keys": "services,data.services",
    },
    "voltx_sms": {
        "label": "VoltX SMS",
        "base_url": "https://api.2oo9.cloud/MXS47FLFX0U/tnevs/@public/api", "auth_header": "mauthapi",
        "getnum_method": "POST", "getnum_path": "/getnum",
        "getnum_body": '{"rid": "{rid}"}',
        "num_keys": "data.full_number,data.no_plus_number,data.number",
        "otp_path": "/success-otp", "otp_list_keys": "data.otps,data,otps",
        "otp_num_keys": "number", "otp_msg_keys": "message", "otp_id_keys": "otp_id,id",
        "ranges_path": "/liveaccess", "ranges_list_keys": "data.services,services",
        "traffic_path": "/console", "traffic_list_keys": "data.hits,hits",
    },
    "stex_sms": {
        "label": "Stex SMS",
        "base_url": "https://api.2oo9.cloud/MXS47FLFX0U/tness/@public/api", "auth_header": "mauthapi",
        "getnum_method": "POST", "getnum_path": "/getnum",
        "getnum_body": '{"rid": "{rid}"}',
        "num_keys": "data.full_number,data.no_plus_number,data.number",
        "otp_path": "/success-otp", "otp_list_keys": "data.otps,data,otps",
        "otp_num_keys": "number", "otp_msg_keys": "message", "otp_id_keys": "otp_id,id",
        "ranges_path": "/liveaccess", "ranges_list_keys": "data.services,services",
        "traffic_path": "/console", "traffic_list_keys": "data.hits,hits",
    },
    "zebra": {
        "label": "Zebra SMS",
        "base_url": "https://api.zebrasms.com/api/v1", "auth_header": "MAuth",
        "getnum_method": "POST", "getnum_path": "/publicapi/getnum",
        "getnum_body": '{"range": "{range}"}',
        "num_keys": "data.rows.0.number",
        "otp_path": "/publicapi/getupdate", "otp_list_keys": "data.rows",
        "otp_num_keys": "number", "otp_msg_keys": "message", "otp_id_keys": "at_ms",
        "ranges_path": "/publicapi/liveaccess", "ranges_list_keys": "data.rows",
    },
    # ---- NP Network (npnetworkbd.cam): one endpoint /api/user, key in the "mauthapi" header; limit 120 requests/min ----
    "npnetwork": {
        "label": "NP Network",
        "base_url": "https://www.npnetworkbd.cam", "auth_header": "mauthapi",
        "getnum_method": "POST", "getnum_path": "/api/user",
        "getnum_body": '{"action": "getnum", "range": "{rid}"}',
        "num_keys": "data.no_plus_number,data.full_number,data.national_number",
        "otp_path": "/api/user?action=otp", "otp_list_keys": "data.otps,otps",
        "otp_num_keys": "number", "otp_msg_keys": "message,otp", "otp_id_keys": "otp_id,time",
        "ranges_path": "/api/user?action=liveaccess", "ranges_list_keys": "data.services,services",
        "traffic_path": "/api/user?action=console", "traffic_list_keys": "data.hits,hits",
    },
    # ---- YE SMS PRO (ye-sms.com): header "authkey"; ranges come as {"ranges": {service: ["flag Country | 880X01"]}}, console rows are lists ----
    "yesms": {
        "label": "YE SMS PRO",
        "base_url": "https://ye-sms.com", "auth_header": "authkey",
        "getnum_method": "POST", "getnum_path": "/api/allocate_number",
        "getnum_body": '{"range_id": "{range}"}',
        "num_keys": "data.full_number,data.national_number",
        "otp_path": "/api/user_numbers", "otp_list_keys": "logs",
        "otp_num_keys": "number", "otp_msg_keys": "full_message,otp_code", "otp_id_keys": "time",
        "ranges_path": "/api/live_access_data", "ranges_list_keys": "ranges",
        "traffic_path": "/api/console_data", "traffic_list_keys": "table",
    },
    # ---- TempNumbers: OTP only (you upload the numbers yourself like a Local Batch; this panel only forwards the OTPs) ----
    "tempnumbers_hook": {
        "label": "TempNumbers - Webhook (recommended, OTP only)",
        "webhook": True, "base_url": "", "auth_header": "", "getnum_method": "POST", "getnum_path": "", "getnum_body": "", "num_keys": "",
        "otp_path": "", "otp_list_keys": "", "otp_num_keys": "", "otp_msg_keys": "", "otp_id_keys": "", "ranges_path": "", "ranges_list_keys": "",
        "hook_num_keys": "data.num,num,number", "hook_msg_keys": "data.sms,sms,message", "hook_cli_keys": "data.cli,cli,sender",
        "hook_id_keys": "data.datetime,data.rid",
    },
    "tempnumbers_cr": {
        "label": "TempNumbers - CR API polling (OTP only)",
        "base_url": "http://147.135.212.197", "auth_header": "", "getnum_method": "POST", "getnum_path": "", "getnum_body": "", "num_keys": "",
        "otp_path": "/crapi/st/viewstats?token={api_key}&records=50",
        "otp_list_keys": "data,records,result,results,rows,stats,items,data.rows,data.data,data.records",
        "otp_num_keys": "num,number,msisdn,phone,to,destination", "otp_msg_keys": "sms,message,msg,text,body,content",
        "otp_id_keys": "id,sms_id,dt,datetime,date,time,timestamp", "otp_cli_keys": "cli,sender,from,service,app",
        "ranges_path": "", "ranges_list_keys": "",
    },
    # ---- Lamix (panel.lamix.org): OTP only - you upload the numbers yourself (Local Batch); the bot polls /api/v1/messages and forwards the OTPs.
    #      Key is sent as  Authorization: Bearer <key>  (change 'Extra Headers' if the panel wants another header, e.g. {"X-API-Key": "{api_key}"}) ----
    "lamix": {
        "label": "Lamix (OTP only)",
        "base_url": "https://panel.lamix.org", "auth_header": "", "extra_headers": '{"Authorization": "Bearer {api_key}"}',
        "getnum_method": "POST", "getnum_path": "", "getnum_body": "", "num_keys": "",
        "otp_path": "/api/v1/messages",
        "otp_list_keys": "data,data.messages,data.items,data.data,messages,items,results,records,rows,data.rows",
        "otp_num_keys": "number,num,msisdn,phone,to,destination,recipient,phone_number",
        "otp_msg_keys": "message,sms,msg,text,body,content,full_message",
        "otp_id_keys": "id,message_id,sms_id,uuid,created_at,received_at,date,time,timestamp",
        "otp_cli_keys": "sender,cli,from,service,app,source",
        "ranges_path": "", "ranges_list_keys": "",
    },
    # ---- MiahSMS: documented API using X-API-Key header ----
    "miahsms": {
        "label": "MiahSMS",
        "base_url": os.environ.get("MIAHSMS_BASE_URL", "https://miahsms.com/bot"), "auth_header": "X-API-Key",
        "api_key": os.environ.get("MIAHSMS_API_KEY", "MIAHSMS_9E8E56CD2AC4B41C3078191A"),
        "getnum_method": "POST", "getnum_path": "/api/getnum",
        "getnum_body": '{"range": "{xrange}"}',
        "num_keys": "data.full_number,data.no_plus_number,data.national_number,data.number,full_number,no_plus_number",
        "otp_path": "/api/success-otp-info", "otp_list_keys": "data.otps,data.data,data.items,data.list,data,otps",
        "otp_num_keys": "number,full_number,phone,no_plus_number,msisdn", "otp_msg_keys": "message,sms,text,body,content",
        "otp_id_keys": "id,otp_id,time,created_at,date,timestamp",
        "otp_cli_keys": "platform,sid,service,app",
        "ranges_path": "/api/liveaccess", "ranges_list_keys": "services",
        "traffic_path": "/api/live-console",
        "traffic_list_keys": "data.hits,data.items,data.entries,data.logs,data.otps,data.list,data.feed,data.data,data.messages,data.console,data",
    },
    "custom": {
        "label": "Custom",
        "base_url": "", "auth_header": "X-API-Key",
        "getnum_method": "POST", "getnum_path": "/getnum",
        "getnum_body": '{"range": "{range}"}',
        "num_keys": "data.full_number,data.no_plus_number,data.number,full_number,number",
        "otp_path": "/otps", "otp_list_keys": "data,data.otps,otps",
        "otp_num_keys": "number", "otp_msg_keys": "message,sms,otp", "otp_id_keys": "otp_id,nid,id",
        "ranges_path": "", "ranges_list_keys": "data.services,services,data.active_ranges,active_ranges,data",
    },
}
MULTI_PRESET_ORDER = ["zenex", "fastxotp", "zebra", "voltx_sms", "stex_sms", "npnetwork", "yesms", "miahsms", "tempnumbers_hook", "tempnumbers_cr", "lamix", "custom"]

_MULTI_SERVICE_ALIASES = {
    "facebook": "Facebook", "fb": "Facebook", "instagram": "Instagram", "insta": "Instagram",
    "whatsapp": "WhatsApp", "whats app": "WhatsApp", "tiktok": "TikTok", "telegram": "Telegram", "tg": "Telegram",
    "discord": "Discord", "paypal": "PayPal", "imo": "Imo", "1xbet": "1xBet", "twitter": "Twitter",
    "google": "Google", "snapchat": "Snapchat", "linkedin": "LinkedIn",
}


def multi_new_panel(name, preset="custom"):
    """Create a fresh Multi Panel dict from a template (API key is always left empty)."""
    pr = MULTI_PRESETS.get(preset) or MULTI_PRESETS["custom"]
    p = {"name": name, "type": MULTI_TYPE, "status": "OFF", "preset": preset if preset in MULTI_PRESETS else "custom",
         "pid": uuid.uuid4().hex[:6], "lastSeenGetnumIds": [], "seeded": False}
    for k, _lbl, _sec in MULTI_FIELDS:
        p[k] = pr.get(k, "")
    p["api_key"] = pr.get("api_key", "")
    if pr.get("webhook"):
        p["webhook_secret"] = uuid.uuid4().hex[:20]        # the panel calls  <your-bot-url>/panelhook/<panel id>/<this secret>
    return p


def multi_apply_preset(p, preset):
    """Overwrite every endpoint/format field with a template (API key + status stay)."""
    pr = MULTI_PRESETS.get(preset)
    if not pr:
        return False
    for k, _lbl, _sec in MULTI_FIELDS:
        if k != "api_key":
            p[k] = pr.get(k, "")
    if preset == "miahsms" and not p.get("api_key"):
        p["api_key"] = pr.get("api_key", "")
    p["preset"] = preset
    return True


def multi_pid(p):
    if not p.get("pid"):
        p["pid"] = uuid.uuid4().hex[:6]
    return p["pid"]


# ---------- webhook push (panel -> bot): the panel POSTs every OTP to  /panelhook/<panel id>/<secret> ----------
_HOOK_QUEUES = {}                      # panel id -> deque of parsed OTP items waiting for the monitor
MONITOR_WAKE = threading.Event()       # wakes the panel monitor immediately when a webhook OTP arrives


def multi_hook_url(p):
    base = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "https://YOUR-BOT.onrender.com").rstrip("/")
    return f"{base}/panelhook/{multi_pid(p)}/{p.get('webhook_secret', '')}"


_HOOK_LOG = {}        # panel id -> last webhook events (what arrived and why it was / wasn't forwarded) - shown in "Test Connection"
_HOOK_EXTRA_NUM = "data.num,num,number,data.number,msisdn,phone,to,destination,data.msisdn,data.phone,data.to,data.destination"
_HOOK_EXTRA_MSG = "data.sms,sms,message,data.message,text,data.text,body,data.body,msg,data.msg,content,data.content"
_HOOK_EXTRA_CLI = "data.cli,cli,sender,from,service,app,data.sender,data.from,data.service"


def _hook_log(pid, status, note, raw=""):
    try:
        dq = _HOOK_LOG.setdefault(pid, deque(maxlen=12))
        dq.append({"t": time.strftime("%H:%M:%S"), "status": status, "note": note, "raw": str(raw)[:260]})
        print(f"🔗 panelhook[{pid}] {status}: {note}")
    except Exception:
        pass


def hook_parse_body(text):
    """Webhook body -> dict. Strict JSON first, then a tolerant pass (// comments, trailing commas, single quotes), then form data, then a regex rescue for num/sms/cli."""
    try:
        return json.loads(text)
    except Exception:
        pass
    try:
        t = re.sub(r'(?m)(?<![:"\w])//.*$|(?<=[,\s])//[^\n"]*$', "", text)
        t = re.sub(r",\s*([}\]])", r"\1", t)
        return json.loads(t)
    except Exception:
        pass
    try:
        q = {k: v[0] for k, v in parse_qs(text).items()}
        if q and any(k in q for k in ("num", "number", "sms", "message", "msisdn", "text")):
            return q
    except Exception:
        pass
    try:
        out = {}
        for key in ("datetime", "rid", "num", "cli", "sms"):
            m = re.search(r'["\']?' + key + r'["\']?\s*[:=]\s*["\']?(.*?)["\']?\s*(?:,\s*["\']?\w+["\']?\s*[:=]|[}\n]|$)', text, re.S)
            if m:
                out[key] = m.group(1).strip()
        if out.get("num") and out.get("sms"):
            return {"data": out}
    except Exception:
        pass
    return None


def hook_hit(method, path, headers=None):
    """Log ANY request that reaches /panelhook (even wrong/short URLs) - the secret is masked."""
    try:
        parts = str(path).split("?")[0].split("/")
        shown = "/".join(parts[:3]) + ("/" + parts[3][:4] + "…" if len(parts) > 3 and parts[3] else "")
        ua = str((headers or {}).get("User-Agent", ""))[:40]
        dq = _HOOK_LOG.setdefault("_hits", deque(maxlen=12))
        dq.append({"t": time.strftime("%H:%M:%S"), "status": method, "note": f"{shown}  UA={ua}", "raw": ""})
    except Exception:
        pass


def hook_log_text(p, n=5):
    hits = list(_HOOK_LOG.get("_hits", []))[-4:]
    extra = ("\nAll requests that reached /panelhook (any panel):\n" + "\n".join(f"{h['t']} {h['status']} {h['note']}" for h in hits)) if hits else "\nNo request has reached /panelhook since the last restart."
    return _hook_log_text(p, n) + extra


def _hook_log_text(p, n=5):
    items = list(_HOOK_LOG.get(multi_pid(p), []))[-n:]
    if not items:
        return "Webhook log: nothing received yet since the last restart (the panel has not called this URL, or the URL in the panel is wrong / the bot was asleep)."
    lines = ["Last webhook calls:"]
    for e in items:
        lines.append(f"{e['t']} [{e['status']}] {e['note']}" + (f"\n   {e['raw']}" if e["status"] != 200 or "no OTP" in e["note"] else ""))
    return "\n".join(lines)


def multi_hook_items(p, payload):
    """Parse a webhook payload ({"clientId":..,"data":{...}} or a list under data) into OTP items."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    wrapped = [dict(payload, data=e) for e in data if isinstance(e, dict)] if isinstance(data, list) else [payload]
    out = []
    for w in wrapped:
        num = re.sub(r"\D", "", str(multi_first(w, (p.get("hook_num_keys") or "") + "," + _HOOK_EXTRA_NUM) or ""))
        message = str(multi_first(w, (p.get("hook_msg_keys") or "") + "," + _HOOK_EXTRA_MSG) or "").strip()
        if not num or not message:
            continue
        code = extract_otp_code(message)
        if not code or code == "N/A":
            continue
        cli = str(multi_first(w, (p.get("hook_cli_keys") or "") + "," + _HOOK_EXTRA_CLI) or "").strip()
        parts = [str(multi_dig(w, k) or "") for k in multi_csv(p.get("hook_id_keys"))]
        uid = "_".join(x for x in parts if x) or message
        uid = f"{uid}_{zlib.crc32(message.encode('utf-8', 'replace')):x}"        # same number + same second but a different SMS = a different OTP
        out.append({"id": f"{num}_{uid}", "number": num, "message": message, "otp": code, "cli": cli, "hook": True})
    return out


def multi_hook_receive(pid, secret, payload, raw=""):
    code_, text_ = _multi_hook_receive(pid, secret, payload)
    _hook_log(pid, code_, text_, raw)
    return code_, text_


def _multi_hook_receive(pid, secret, payload):
    """-> (http_status, text). 403 = wrong secret, 404 = unknown panel, 200 = accepted (or ignored while the panel is OFF)."""
    p = multi_panel_by_pid(pid)
    expected = (p or {}).get("webhook_secret") or ""
    if not p or not expected:
        return 404, "unknown panel"
    if not hmac.compare_digest(str(secret).encode("utf-8", "replace"), str(expected).encode("utf-8", "replace")):
        return 403, "forbidden"
    if p.get("status") != "ON":
        return 200, "panel is OFF - ignored"
    if payload is None:
        return 400, "body is not JSON/form data"
    items = multi_hook_items(p, payload)
    if not items:
        return 200, "no OTP in this event (number / message / code not found in the payload - see the sample below)"
    q = _HOOK_QUEUES.setdefault(pid, deque(maxlen=500))
    q.extend(items)
    MONITOR_WAKE.set()
    return 200, f"queued {len(items)}"


def multi_panel_by_pid(pid):
    for p in bot_settings.get("panels", []):
        if p.get("type") == MULTI_TYPE and p.get("pid") == pid:
            return p
    return None


def multi_panel_index(pid):
    for i, p in enumerate(bot_settings.get("panels", [])):
        if p.get("type") == MULTI_TYPE and p.get("pid") == pid:
            return i
    return None


def multi_store(pid, create=True):
    ms = bot_settings.setdefault("multi_services", {}) if create else bot_settings.get("multi_services", {})
    if create:
        return ms.setdefault(pid, {})
    return ms.get(pid, {})


def multi_drop_store(pid):
    try:
        bot_settings.get("multi_services", {}).pop(pid, None)
    except Exception:
        pass


def multi_active_panels():
    return [p for p in bot_settings.get("panels", [])
            if p.get("type") == MULTI_TYPE and p.get("status") == "ON" and p.get("base_url") and p.get("getnum_path")]


def _multi_panels_for_lists(only_active):
    if only_active:
        return multi_active_panels()
    return [p for p in bot_settings.get("panels", []) if p.get("type") == MULTI_TYPE]


def multi_service_names(only_active=True):
    names = set()
    for p in _multi_panels_for_lists(only_active):
        names.update(multi_store(multi_pid(p), False).keys())
    return names


def multi_country_names(service, only_active=True):
    names = set()
    for p in _multi_panels_for_lists(only_active):
        names.update((multi_store(multi_pid(p), False).get(service) or {}).keys())
    return names


def multi_pairs(service, country):
    """[(panel, range), ...] for every ACTIVE Multi Panel that has ranges for this service+country."""
    out = []
    for p in multi_active_panels():
        for r in (multi_store(multi_pid(p), False).get(service, {}).get(country) or []):
            out.append((p, str(r)))
    return out


def multi_has_service(svc_norm, cty_norm=None):
    for p in bot_settings.get("panels", []):
        if p.get("type") != MULTI_TYPE:
            continue
        for srv, cnts in multi_store(multi_pid(p), False).items():
            if _norm_key(srv) == svc_norm:
                if cty_norm is None or any(_norm_key(c) == cty_norm for c in cnts):
                    return True
    return False


# ---------- generic HTTP / JSON helpers ----------
def multi_clean_rid(r):
    return str(r).replace("+", "").replace("X", "").replace("x", "").replace("*", "").strip()


def multi_csv(v):
    return [x.strip() for x in str(v or "").split(",") if x.strip()]


def multi_dig(obj, path):
    cur = obj
    for part in str(path).strip().split("."):
        if part == "":
            continue
        if isinstance(cur, dict):
            if part in cur:
                cur = cur[part]
            else:
                return None
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def multi_first(obj, keys_csv):
    for k in multi_csv(keys_csv):
        v = multi_dig(obj, k)
        if v is not None and v != "" and v != [] and v != {}:
            return v
    return None


def multi_headers(p):
    key = (p.get("api_key") or "").strip()
    h = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Mozilla/5.0"}
    name = (p.get("auth_header") or "").strip()
    if key and name:
        h[name] = key
    extra = (p.get("extra_headers") or "").strip()
    if extra:
        try:
            d = json.loads(extra)
            if isinstance(d, dict):
                for k, v in d.items():
                    h[str(k)] = str(v).replace("{api_key}", key)
        except Exception:
            pass
    return h


def multi_url(p, path):
    path = (path or "").strip().replace("{api_key}", (p.get("api_key") or "").strip())
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return (p.get("base_url") or "").strip().rstrip("/") + "/" + path.lstrip("/")


def _multi_json_loose(text):
    """Parse JSON even when the panel adds a BOM, whitespace or junk (PHP warning / HTML) before or after it."""
    t = str(text or "").lstrip("\ufeff").strip()
    if not t:
        raise ValueError("empty")
    try:
        return json.loads(t)
    except Exception:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = t.find(opener), t.rfind(closer)
        if i != -1 and j > i:
            try:
                return json.loads(t[i:j + 1])
            except Exception:
                continue
    raise ValueError("not json")


def _net_err_text(e, secret=""):
    """Short, readable reason for a failed request: the INNERMOST cause (DNS / timeout / SSL / refused ...) instead of the long, cut-off
    'Max retries exceeded with url ...' text."""
    inner, seen = e, set()
    while id(inner) not in seen:
        seen.add(id(inner))
        nxt = getattr(inner, "reason", None) or getattr(inner, "__cause__", None) or getattr(inner, "__context__", None)
        if nxt is None and getattr(inner, "args", None) and isinstance(inner.args[0], BaseException):
            nxt = inner.args[0]
        if nxt is None:
            break
        inner = nxt
    name, txt = type(inner).__name__, str(inner)
    low = (name + " " + txt).lower()
    if "nameresolution" in low or "name or service not known" in low or "getaddrinfo" in low or "gaierror" in low or "temporary failure in name" in low:
        why = "DNS lookup failed - this server cannot find the remote domain name"
    elif "timed out" in low or "timeout" in low:
        why = "connection timed out - the remote server did not answer (blocked / too slow)"
    elif "ssl" in low or "certificate" in low:
        why = "SSL/certificate error: " + txt[:90]
    elif "refused" in low:
        why = "connection refused by the remote server"
    elif "reset" in low or "aborted" in low or "remotedisconnected" in low:
        why = "connection reset by the remote server (it may block this server's IP)"
    elif "unreachable" in low or "no route" in low:
        why = "network unreachable from this server"
    else:
        why = f"{name}: {txt[:100]}"
    return why.replace(secret, "***") if secret else why


def multi_http(p, method, path, body=None, timeout=15):
    """Returns (json_data | None, error_text | None).  A GET that fails or comes back as non-JSON is retried once (the first call after a pause
    often hits a rate-limit / warm-up page - that is why 'Test Connection' failed the first time and worked the second time)."""
    is_get = str(method).upper() == "GET"
    last_err = "unknown error"
    for attempt in range(2 if is_get else 1):
        if attempt:
            time.sleep(1.5)
        try:
            url = multi_url(p, path)
            if is_get:
                r = poll_get(url, headers=multi_headers(p), timeout=timeout)
            else:
                r = poll_post(url, headers=multi_headers(p), json=body if body is not None else {}, timeout=timeout)
        except Exception as e:
            key = (p.get("api_key") or "").strip()
            try:
                _host = urlparse(multi_url(p, path)).netloc
            except Exception:
                _host = ""
            last_err = f"connection failed ({_host}): {_net_err_text(e, key)}"
            continue
        if not (200 <= r.status_code < 300):
            last_err = f"HTTP {r.status_code}: {str(r.text)[:120]}"
            if r.status_code in (429, 500, 502, 503, 504) and attempt == 0 and is_get:
                continue
            return None, last_err
        try:
            return _multi_json_loose(r.text), None
        except Exception:
            snippet = re.sub(r"\s+", " ", str(r.text or ""))[:100]
            key = (p.get("api_key") or "").strip()
            if key:
                snippet = snippet.replace(key, "***")
            last_err = "response is not JSON" + (f" (got: {snippet})" if snippet else " (empty response)")
    return None, last_err


def multi_build_body(p, rng):
    tpl = (p.get("getnum_body") or "").strip()
    if not tpl:
        return {}
    rng = str(rng).strip()
    esc = lambda x: json.dumps(x)[1:-1]
    _xr = rng.upper().lstrip("+")
    if not _xr.endswith("XXX"):
        _xr = multi_clean_rid(_xr) + "XXX"
    txt = (tpl.replace("{xrange}", esc(_xr)).replace("{range}", esc(rng)).replace("{rid}", esc(multi_clean_rid(rng)))
              .replace("{plus_range}", esc("+" + rng.lstrip("+"))))
    try:
        return json.loads(txt)
    except Exception:
        return None


_MIAH_RECENT = deque(maxlen=3000)


def multi_allocate_number(p, rng):
    """Get one number from this panel for the given range. Returns (digits_str | None, error | None)."""
    if p.get("preset") == "miahsms":      # bot_.py-র মতো: ৩ বার চেষ্টা, আগে দেওয়া নম্বর বাদ
        err = "no number"
        for _i in range(3):
            n, err = _multi_allocate_number_once(p, rng)
            if n and n not in _MIAH_RECENT:
                _MIAH_RECENT.append(n)
                return n, None
            if n:
                err = "duplicate number"
            time.sleep(0.4)
        return None, err
    return _multi_allocate_number_once(p, rng)


def _multi_allocate_number_once(p, rng):
    method = (p.get("getnum_method") or "POST").upper()
    path = (p.get("getnum_path") or "").strip()
    if not path:
        return None, "GetNum path not set"
    rng_s = str(rng).strip()
    path = path.replace("{range}", rng_s).replace("{rid}", multi_clean_rid(rng_s))
    body = None
    if method != "GET":
        body = multi_build_body(p, rng_s)
        if body is None:
            return None, "GetNum body template is not valid JSON"
    data, err = multi_http(p, method, path, body, timeout=20)
    if data is None:
        return None, err
    if isinstance(data, dict):
        meta = data.get("meta")
        if isinstance(meta, dict) and meta.get("code") not in (None, 0, "0", 200, "200"):
            return None, str(meta.get("error") or meta.get("message") or data.get("message") or "API error")[:150]
        if data.get("success") in (False, "false", 0, "0") or str(data.get("status", "")).lower() in ("error", "failed", "fail"):
            return None, str(data.get("message") or data.get("error") or "API returned error")[:150]
    raw = multi_first(data, p.get("num_keys"))
    if raw is None or isinstance(raw, (dict, list)):
        msg = data.get("message") if isinstance(data, dict) else None
        return None, str(msg or "number not found in response")[:150]
    num = re.sub(r"\D", "", str(raw))
    if len(num) < 6:
        return None, "invalid number in response"
    return num, None


def multi_extract_otps(p, data):
    """Normalize an OTP-list response into [{id, number, message, otp}, ...]."""
    lst = None
    for k in multi_csv(p.get("otp_list_keys")):
        v = multi_dig(data, k)
        if isinstance(v, list):
            lst = v
            break
    if lst is None and isinstance(data, list):
        lst = data
    out = []
    for it in (lst or []):
        if isinstance(it, (list, tuple)) and len(it) >= 3:
            # Row-style API: [service, number, message, datetime]  (e.g. CR API viewstats) -> give the columns names + keep numeric keys ("1", "2" ...)
            row = list(it)
            it = {str(i): v for i, v in enumerate(row)}
            it.update({"cli": row[0], "number": row[1], "num": row[1], "message": row[2], "sms": row[2]})
            if len(row) > 3:
                it.update({"datetime": row[3], "dt": row[3]})
        if not isinstance(it, dict):
            continue
        num = re.sub(r"\D", "", str(multi_first(it, p.get("otp_num_keys")) or ""))
        if not num:
            continue
        message = str(multi_first(it, p.get("otp_msg_keys")) or "").strip()
        raw_otp = str(it.get("otp") or it.get("otp_code") or "").strip()
        if raw_otp.isdigit() and 3 <= len(raw_otp) <= 8:
            code = raw_otp
            if not message:
                message = f"OTP: {code}"
        else:
            code = extract_otp_code(message) if message else None
        if not message or not code or code == "N/A":
            continue
        oid = str(multi_first(it, p.get("otp_id_keys")) or "").strip()
        oid = f"{num}_{oid}" if oid else f"{num}_{message}"
        cli = str(multi_first(it, p.get("otp_cli_keys")) or "").strip()
        out.append({"id": oid, "number": num, "message": message, "otp": code, "cli": cli})
    return out


def multi_clean_service(name):
    n = re.sub(r"[^A-Za-z0-9 ]+", "", str(name or "")).strip()
    if not n:
        return "Unknown"
    return _MULTI_SERVICE_ALIASES.get(n.lower(), n[:1].upper() + n[1:])


def multi_fetch_live(p):
    """Fetch live ranges from the panel. Returns ([(service, range), ...] | None, error | None)."""
    path = (p.get("ranges_path") or "").strip()
    if not path:
        return None, "Live Ranges Path is not set"
    data, err = multi_http(p, "GET", path, timeout=20)
    if data is None:
        return None, err
    lst = None
    for k in multi_csv(p.get("ranges_list_keys")):
        v = multi_dig(data, k)
        if isinstance(v, list):
            lst = v
            break
    if lst is None and isinstance(data, list):
        lst = data
    if lst is None:
        return None, "ranges list not found in response"
    out = []
    for it in lst:
        if not isinstance(it, dict):
            continue
        svc = it.get("sid") or it.get("sender") or it.get("service") or it.get("app") or it.get("application") or it.get("name") or "Unknown"
        rngs = it.get("ranges")
        if isinstance(rngs, list):
            for r in rngs:
                if isinstance(r, dict):
                    r = r.get("range") or r.get("rid") or r.get("prefix")
                if r:
                    out.append((multi_clean_service(svc), str(r).strip()))
        else:
            r = it.get("range") or it.get("rid") or it.get("prefix")
            if r:
                out.append((multi_clean_service(svc), str(r).strip()))
    return out, None


def multi_import_live(p):
    """Import live ranges into this panel's store (country auto-detected). Returns (added, skipped, error)."""
    items, err = multi_fetch_live(p)
    if items is None:
        return 0, 0, err
    st = multi_store(multi_pid(p))
    added = skipped = 0
    for svc, rng in items:
        digits = re.sub(r"\D", "", rng)
        country = None
        if digits:
            try:
                _, iso = get_flag_and_code("+" + digits)
                country = _country_name_from_iso(iso) if iso and iso != "XX" else None
            except Exception:
                country = None
        if not country:
            skipped += 1
            continue
        country = country.title()
        lst = st.setdefault(svc, {}).setdefault(country, [])
        clean = rng.lstrip("+")
        if clean not in lst:
            lst.append(clean)
            added += 1
    return added, skipped, None


_LIVE_TRAFFIC_KEYS = ("traffic", "count", "total", "sms_count", "otp_count", "hits", "hit_count", "qty", "volume", "messages", "received", "cnt",
                      "success", "success_count", "otps", "requests", "today", "last_hour", "percent", "percentage")
_MP_LIVE = {}      # pid -> {"ts": time, "svcs": [...]}   (so the buttons can refer to a service / range by its position)
_RANGE_HITS = deque(maxlen=20000)     # (time, panel id, number digits, service key | None) - every new OTP this bot received from a Multi panel


def _svc_norm(x):
    return re.sub(r"[^a-z0-9]", "", str(x or "").lower())


def range_hit(p, num, message=""):
    """Remember one received OTP (from ANY panel / the Nexa feed) so the Import screen can show how busy each number range is."""
    try:
        d = detect_service(message) if message else None
        _RANGE_HITS.append((time.time(), (multi_pid(p) if isinstance(p, dict) and p.get("type") == MULTI_TYPE else ""), re.sub(r"\D", "", str(num)), _svc_norm(d) or None))
    except Exception:
        pass


_FEED_COUNT_KEYS = ("count", "total", "hits", "cnt", "qty", "traffic", "volume")
_HINTS = {}          # (service, range) -> country name written next to the range by the panel (used when the digits do not identify the country)
_RAW_SAMPLES = {}    # pid -> {"live": text, "feed": text, "feed_path": path}   (shown by the 🔎 debug button - helps adapting a new panel)


def _raw_sample(data, n=900):
    try:
        return json.dumps(data, ensure_ascii=False)[:n]
    except Exception:
        return str(data)[:n]
_FEED_INFO = {}      # pid -> {"n": rows read, "err": error text | ""}


def _feed_row(it):
    """One row of the panel's live console -> (number digits, service key | None, range digits, weight) or None.
    Understands rows with a number (counted by its prefix) and/or an explicit range (+ an optional count column)."""
    if isinstance(it, dict):
        num = re.sub(r"\D", "", str(multi_first(it, "number,num,msisdn,phone,to,full_number") or ""))
        rng = re.sub(r"\D", "", str(multi_first(it, "range,rid,prefix,range_name,rangename") or ""))
        msg = str(multi_first(it, "message,sms,text,body") or "")
        svc_field = multi_first(it, "sid,service,app,application,sender,cli,platform")
        w = 1.0
        for k in _FEED_COUNT_KEYS:
            v = it.get(k)
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)) or (isinstance(v, str) and re.fullmatch(r"\d+(\.\d+)?", v.strip())):
                w = float(v)
                break
    elif isinstance(it, (list, tuple)):
        strs = [str(x) for x in it]
        first = strs[0].strip() if strs else ""
        num, rng = "", ""
        svc_idx = 0
        if re.fullmatch(r"\+?[0-9Xx*]+", first):                   # YE SMS PRO style: ["22899XXX", "🇹🇬 Togo", "message", "PayPal", time_ms]
            if re.search(r"[Xx*]", first):
                rng = re.sub(r"\D", "", first)
            elif 8 <= len(first.lstrip("+")) <= 15:
                num = first.lstrip("+")
            svc_idx = 3
        if not num and not rng:                                      # other row styles: take the first phone-like STRING (never a numeric timestamp)
            num = next((re.sub(r"\D", "", x) for x, raw in zip(strs, it) if isinstance(raw, str) and re.fullmatch(r"\+?\d{8,15}", x.strip())), "")
        msg = max((x for x, raw in zip(strs, it) if isinstance(raw, str)), key=len, default="")
        svc_field = strs[svc_idx] if len(strs) > svc_idx and isinstance(it[svc_idx], str) else (strs[0] if strs else None)
        w = 1.0
    else:
        return None
    d = detect_service(msg) if msg else None
    _lab = _svc_norm(svc_field) if svc_field else ""
    if _lab in ("unknown", "none", "null", "na", "other"):
        _lab = ""
    svc = _lab or _svc_norm(d) or None      # the panel's own sid label first, message keywords second
    if not num and not rng:
        return None
    return (num, svc, rng, w)


_NO_CONSOLE_PRESETS = {"zebra"}      # Zebra SMS: documented API = getnum / getupdate / liveaccess only (no live console)


def _feed_candidates(p):
    """Where this panel's live console probably is when the admin did not set 'Live Traffic Feed Path':
    these panels expose it next to their live-ranges path (liveaccess -> console). A found path is remembered; a miss is not retried for 1 hour."""
    if p.get("preset") in _NO_CONSOLE_PRESETS:
        return []
    if p.get("traffic_path_auto"):
        return [p["traffic_path_auto"]]
    if time.time() - float(p.get("traffic_auto_fail") or 0) < 3600:
        return []
    rp = (p.get("ranges_path") or "").strip()
    if not rp:
        return []
    if "liveaccess" in rp.lower():
        return [re.sub("liveaccess", "console", rp, flags=re.I)]
    base = rp.split("?")[0].rpartition("/")[0]
    return [f"{base}/console"] if base else []


def multi_fetch_feed(p):
    """Rows of the panel's LIVE CONSOLE: [(number, service key | None, range, weight)] or None when not available.
    Uses 'Live Traffic Feed Path' when set, otherwise tries the panel's console path automatically (see _feed_candidates)."""
    pid = multi_pid(p)
    path = (p.get("traffic_path") or "").strip()
    cands = [path] if path else _feed_candidates(p)
    if not cands:
        if p.get("preset") in _NO_CONSOLE_PRESETS:
            _FEED_INFO[pid] = {"n": 0, "err": "", "no_console": True}
        elif not path and p.get("traffic_auto_fail"):
            _FEED_INFO[pid] = {"n": 0, "err": "", "auto_missing": True}
        else:
            _FEED_INFO.pop(pid, None)
        return None
    last_err = ""
    for cand in cands:
        data, err = multi_http(p, "GET", cand, timeout=15)
        if data is None:
            last_err = f"{cand} -> {str(err or 'request failed')[:100]}"
            continue
        _RAW_SAMPLES.setdefault(pid, {})["feed"] = f"GET {cand}\n" + _raw_sample(data)
        lst = None
        for k in multi_csv(p.get("traffic_list_keys") or "data.hits,hits,data,items,logs,rows,data.rows"):
            v = multi_dig(data, k)
            if isinstance(v, list):
                lst = v
                break
        if lst is None and isinstance(data, list):
            lst = data
        if lst is None:
            last_err = "list not found - check 'Live Traffic List Keys'"
            continue
        out = []
        for it in lst:
            r = _feed_row(it)
            if r:
                out.append(r)
        if not path:
            if not out:
                last_err = "feed found but it has no usable rows"
                continue
            p["traffic_path_auto"] = cand
        _FEED_INFO[pid] = {"n": len(out), "err": "", "path": cand, "auto": not path}
        return out
    if path:
        _FEED_INFO[pid] = {"n": 0, "err": last_err or "request failed"}
    else:
        p["traffic_auto_fail"] = time.time()
        _FEED_INFO[pid] = {"n": 0, "err": "", "auto_missing": True, "auto_err": last_err}
        _RAW_SAMPLES.setdefault(pid, {}).pop("feed", None)
    return None


def _range_digits(r):
    return re.sub(r"\D", "", str(r))      # "9370XXX" -> "9370"


def _mp_apply_traffic(p, groups):
    """Fill every range's traffic when the panel itself gave none. Returns the source:
    'panel' | 'feed' | 'feed+bot' | 'bot' (hits whose number starts with the range) | 'country' (recent OTPs per service+country) | None."""
    if any(r["traffic"] is not None for rs in groups.values() for r in rs):
        return "panel"
    feed = multi_fetch_feed(p)
    pooled = []
    if feed is None:
        # this panel has no live console of its own (e.g. Zebra): use the live consoles of your OTHER panels as a demand estimate
        for op in bot_settings.get("panels", []):
            if op is p or op.get("type") != MULTI_TYPE or op.get("preset") in _NO_CONSOLE_PRESETS:
                continue
            if not (op.get("traffic_path") or op.get("traffic_path_auto")):
                continue
            try:
                rows = multi_fetch_feed(op)
            except Exception:
                rows = None
            pooled += [r for r in (rows or []) if r[0]]          # only number-based rows can be matched by prefix
    cutoff = time.time() - 7200
    own = [(n, sv) for (t, pp, n, sv) in list(_RANGE_HITS) if t >= cutoff]      # every OTP this bot received, from any panel
    if feed is not None or own or pooled:
        hits = list(feed or []) + [(n, sv, "", w) for (n, sv, _r, w) in pooled] + [(n, sv, "", 1.0) for (n, sv) in own]
        lens = {len(_range_digits(r["range"])) for rs in groups.values() for r in rs if _range_digits(r["range"])}
        cnt = {}
        for num, sv, rng, w in hits:
            if rng:                                   # the live console names the range itself
                key = (sv, rng)
                cnt[key] = cnt.get(key, 0) + w
                continue
            for L in lens:
                if len(num) >= L:
                    key = (sv, num[:L])
                    cnt[key] = cnt.get(key, 0) + w
        for name, rs in groups.items():
            sn = _svc_norm(name)
            for r in rs:
                pre = _range_digits(r["range"])
                r["traffic"] = float(cnt.get((sn, pre), 0) + cnt.get((None, pre), 0)) if pre else 0.0
        if feed is None and pooled:
            return "pooled"
        return "feed+bot" if feed is not None and own else ("feed" if feed is not None else "bot")
    # nothing per range yet -> country level: how many recent OTPs (last hour) this service got in that country
    try:
        rt = [t for t in recent_traffic if time.time() - t.get("time", 0) <= 3600]
    except Exception:
        rt = []
    if not rt:
        return None
    by = {}
    for t in rt:
        k = (_svc_norm(t.get("service")), str(t.get("iso", "")).upper())
        by[k] = by.get(k, 0) + 1
    for name, rs in groups.items():
        sn = _svc_norm(name)
        for r in rs:
            try:
                _, iso = get_flag_and_code("+" + _range_digits(r["range"]))
            except Exception:
                iso = ""
            r["traffic"] = float(by.get((sn, str(iso).upper()), 0))
    return "country"


def _live_num(d):
    """Traffic number of one live-range entry, if the panel sends one (None otherwise)."""
    if not isinstance(d, dict):
        return None
    for k in _LIVE_TRAFFIC_KEYS:
        v = d.get(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str) and re.fullmatch(r"\d+(\.\d+)?", v.strip()):
            return float(v.strip())
    return None


def multi_fetch_live_ex(p):
    """Like multi_fetch_live but keeps the traffic number the panel may send: ([{service, range, traffic}], error)."""
    path = (p.get("ranges_path") or "").strip()
    if not path:
        return None, "Live Ranges Path is not set"
    data, err = multi_http(p, "GET", path, timeout=20)
    if data is None:
        return None, err
    _RAW_SAMPLES.setdefault(multi_pid(p), {})["live"] = f"GET {path}\n" + _raw_sample(data)
    lst = None
    for k in multi_csv(p.get("ranges_list_keys")):
        v = multi_dig(data, k)
        if isinstance(v, dict) and v and all(isinstance(x, (list, tuple)) for x in v.values()):
            lst = [{"sid": svc_name, "ranges": rs_} for svc_name, rs_ in v.items()]       # service -> [ranges] mapping
            break
        if isinstance(v, list):
            lst = v
            break
    if lst is None and isinstance(data, list):
        lst = data
    if lst is None:
        return None, "ranges list not found in response"
    out = {}
    for it in lst:
        if not isinstance(it, dict):
            continue
        svc = (it.get("sid") or it.get("sender") or it.get("service") or it.get("app") or it.get("application") or it.get("app_name")
               or it.get("service_name") or it.get("application_name") or it.get("cli") or it.get("name") or "Unknown")
        svc = multi_clean_service(svc)
        rngs = it.get("ranges")
        entries = []
        if isinstance(rngs, list):
            for r in rngs:
                tr = _live_num(r)
                if isinstance(r, dict):
                    r = r.get("range") or r.get("rid") or r.get("prefix")
                if r:
                    r = str(r).strip()
                    if "|" in r:                                    # "🔥 🏳️ Bangladesh | 880X01" -> range + country name
                        left, _, r = r.rpartition("|")
                        r = r.strip()
                        _hint = re.sub(r"[^A-Za-z' \-]", "", left).strip()
                        if _hint:
                            _HINTS[(svc, r)] = _hint
                    entries.append((r, tr))
        else:
            r = it.get("range") or it.get("rid") or it.get("prefix") or it.get("range_name") or it.get("rangename") or it.get("number_range")
            if r:
                entries.append((str(r).strip(), _live_num(it)))
        for r, tr in entries:
            key = (svc, r)
            if key not in out or (tr is not None and (out[key] is None or tr > out[key])):
                out[key] = tr
    return [{"service": k[0], "range": k[1], "traffic": v} for k, v in out.items()], None


def _multi_range_country(rng):
    digits = re.sub(r"\D", "", str(rng))
    if not digits:
        return None
    try:
        _, iso = get_flag_and_code("+" + digits)
        c = _country_name_from_iso(iso) if iso and iso != "XX" else None
        return c.title() if c else None
    except Exception:
        return None


def multi_live_catalog(p, force=False):
    """Live ranges grouped by service, BUSIEST FIRST (services and the ranges inside them). Cached 10 min. Returns (list | None, error | None)."""
    pid = multi_pid(p)
    c = _MP_LIVE.get(pid)
    if c and not force and time.time() - c["ts"] < 600:
        _mp_live_mark(p, c["svcs"])
        return c["svcs"], None
    items, err = multi_fetch_live_ex(p)
    if items is None:
        return None, err
    groups = {}
    skipped = 0
    for it in items:
        cnt = _multi_range_country(it["range"]) or _HINTS.get((it["service"], it["range"]), "").title() or None
        if not cnt:
            skipped += 1
            continue
        groups.setdefault(it["service"], []).append({"range": it["range"].lstrip("+"), "country": cnt, "traffic": it["traffic"], "exists": False})
    tsrc = _mp_apply_traffic(p, groups)
    hidden = 0
    if tsrc in ("panel", "feed", "feed+bot") and p.get("live_only", True):      # only ranges that are actually active in the panel's live console
        for name in list(groups.keys()):
            keep = [r for r in groups[name] if (r["traffic"] or 0) > 0]
            hidden += len(groups[name]) - len(keep)
            if keep:
                groups[name] = keep
            else:
                del groups[name]
    svcs = []
    for name, rs in groups.items():
        _order = {id(r): i for i, r in enumerate(rs)}               # the panel's own order breaks ties
        rs.sort(key=lambda x: (-(x["traffic"] if x["traffic"] is not None else -1), _order[id(x)]))
        tot = sum(x["traffic"] for x in rs if x["traffic"] is not None)
        svcs.append({"name": name, "ranges": rs, "traffic": tot if any(x["traffic"] is not None for x in rs) else None})
    _sorder = {id(sv): i for i, sv in enumerate(svcs)}
    svcs.sort(key=lambda x: (-(x["traffic"] if x["traffic"] is not None else -1), _sorder[id(x)]))      # busiest service first; ties / no data = the panel's own order
    _MP_LIVE[pid] = {"ts": time.time(), "svcs": svcs, "skipped": skipped, "tsrc": tsrc, "hidden": hidden}
    _mp_live_mark(p, svcs)
    return svcs, None


def mp_traffic_note(pid, short=False):
    base = _mp_traffic_note_base(pid)
    fi = _FEED_INFO.get(pid)
    if fi is None:
        return base
    if fi.get("no_console"):
        return base + "\nℹ️ This panel's API has no live console (only the list of ranges that delivered recently)."
    if fi.get("auto_missing"):
        return base + "\nℹ️ No live console was found automatically for this panel" + (f" (tried {fi['auto_err']})" if fi.get("auto_err") else "") + ". If it has one, put its path in 'Live Traffic Feed Path'."
    if fi.get("err"):
        return base + f"\n⚠️ Live console: {fi['err']}"
    return base + f"\n📡 Live console{' (found automatically: ' + str(fi.get('path')) + ')' if fi.get('auto') else ''} rows read: {fi['n']}" + (" (0 usable rows - check 'Live Traffic List Keys')" if not fi["n"] else "")


def _mp_traffic_note_base(pid):
    src = (_MP_LIVE.get(pid) or {}).get("tsrc")
    if src == "panel":
        return "🔥 = traffic number sent by the panel (busiest first)"
    if src == "country":
        return "🔥 = OTPs this service got in that COUNTRY in the last hour (per-range numbers are not available yet, so all ranges of one country share the same count). 💤0 = none. Busiest first."
    if src == "pooled":
        return ("🔥 = demand estimate: hits counted from the live consoles of your OTHER panels (+ OTPs this bot received), matched by number prefix. "
                "This panel has no live console of its own. 💤0 = no hit seen. Busiest first.")
    if src in ("feed", "feed+bot", "bot"):
        what = {"feed": "the panel's live feed", "feed+bot": "the panel's live feed + OTPs this bot received", "bot": "OTPs this bot received (since its last restart)"}[src]
        return f"🔥 = number of recent hits on the range, counted from {what}. 💤0 = no hit seen. Busiest first."
    return "ℹ️ This panel gives no traffic numbers, so services and ranges are shown in the panel's own order (it lists the ranges that delivered recently). (Set 'Live Traffic Feed Path' if the panel has a live console.)"


def _mp_live_target(p, name):
    """The name a live service will be SAVED under (the admin's custom name, else the panel's own name)."""
    t = (p.get("live_names") or {}).get(name)
    return t if t else name


def _mp_live_mark(p, svcs):
    """Refresh 'target' + 'exists' flags (needed after a rename or after ranges were added)."""
    st = multi_store(multi_pid(p))
    for sv in svcs:
        sv["target"] = _mp_live_target(p, sv["name"])
        for r in sv["ranges"]:
            r["exists"] = r["range"] in st.get(sv["target"], {}).get(r["country"], [])


def multi_clean_custom_name(text):
    return re.sub(r"[^A-Za-z0-9 ]+", "", str(text or "")).strip()[:30]


def multi_add_live_item(pid, svc, rng):
    """Add ONE chosen range. Returns 'added' | 'exists' | 'nocountry'."""
    cnt = _multi_range_country(rng)
    if not cnt:
        return "nocountry"
    clean = str(rng).lstrip("+")
    lst = multi_store(pid).setdefault(svc, {}).setdefault(cnt, [])
    if clean in lst:
        return "exists"
    lst.append(clean)
    return "added"


_MP_LIVE_PAGE = 20


def _fmt_traffic(v):
    return f"{int(v)}" if v is not None and float(v).is_integer() else (f"{v:g}" if v is not None else "")


def _traffic_tag(v):
    return ("🔥" if v and v > 0 else "💤") + _fmt_traffic(v)


def _mp_live_services_view(mp, svcs):
    pid = multi_pid(mp)
    has_tr = any(x["traffic"] is not None for x in svcs)
    _src = (_MP_LIVE.get(pid) or {}).get("tsrc")
    txt = (f"📥 <b>Import from {html.escape(mp['name'])}</b>\n\nPick a service. Inside it you will see its ranges with the traffic count "
           f"and can tap only the ranges you want. Nothing is added until you tap a range.\n"
           + ("🔥 Sorted by traffic: the busiest service is first." if _src else "ℹ️ No traffic numbers for this panel, so the list is in the panel's own order."))
    rows, row = [], []
    for i, sv in enumerate(svcs[:48]):
        lab = f"{sv.get('target') or sv['name']} ({len(sv['ranges'])})"
        row.append({"text": lab, "callback_data": f"mpls|{pid}|{i}|0", "style": "primary"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if len(svcs) > 48:
        txt += f"\n\n(Showing the first 48 of {len(svcs)} services)"
    _hid = (_MP_LIVE.get(pid) or {}).get("hidden", 0)
    _tsrc = (_MP_LIVE.get(pid) or {}).get("tsrc")
    if _tsrc in ("panel", "feed", "feed+bot"):
        _on = mp.get("live_only", True)
        rows.append([{"text": ("👁 Only active (live console) ranges: ON" + (f" · {_hid} hidden" if _hid else "")) if _on else "👁 Showing ALL ranges (tap = only active)", "callback_data": f"mpltg|{pid}", "style": "primary"}])
    rows.append([{"text": "🔎 Debug: show raw panel data", "callback_data": f"mplraw|{pid}", "style": "primary"}])
    rows.append([{"text": "➕ Import ALL (every service)", "callback_data": f"mplall|{pid}", "style": "danger"}])
    rows.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{multi_panel_index(pid)}", "style": "primary"}])
    return txt, {"inline_keyboard": rows}


def _mp_live_ranges_view(mp, svcs, si, pg):
    pid = multi_pid(mp)
    sv = svcs[si]
    rs = sv["ranges"]
    pages = max(1, (len(rs) + _MP_LIVE_PAGE - 1) // _MP_LIVE_PAGE)
    pg = max(0, min(pg, pages - 1))
    part = rs[pg * _MP_LIVE_PAGE:(pg + 1) * _MP_LIVE_PAGE]
    has_tr = any(x["traffic"] is not None for x in rs)
    added_n = sum(1 for x in rs if x["exists"])
    tgt = sv.get("target") or sv["name"]
    txt = (f"📥 <b>{html.escape(sv['name'])}</b> — {len(rs)} range(s), {added_n} already added\n"
           f"💾 Will be saved as: <b>{html.escape(tgt)}</b>\n"
           f"Page {pg + 1}/{pages}. Tap a range to add it.")
    if has_tr:
        best = rs[0]
        txt += f"\n🔥 Busiest: <code>{html.escape(best['range'])}</code> ({html.escape(best['country'])}) — {_fmt_traffic(best['traffic'])} hit(s)\n<i>{html.escape(mp_traffic_note(pid))}</i>"
    rows = []
    for k, rg in enumerate(part):
        gi = pg * _MP_LIVE_PAGE + k
        lab = ("✅ " if rg["exists"] else "") + f"{rg['range']} · {rg['country']}" + (f" · {_traffic_tag(rg['traffic'])}" if rg["traffic"] is not None else "")
        rows.append([{"text": lab, "callback_data": f"mplr|{pid}|{si}|{gi}", "style": "success" if rg["exists"] else "primary"}])
    nav = []
    if pg > 0:
        nav.append({"text": "⬅️ Prev", "callback_data": f"mpls|{pid}|{si}|{pg - 1}", "style": "primary"})
    if pg < pages - 1:
        nav.append({"text": "Next ➡️", "callback_data": f"mpls|{pid}|{si}|{pg + 1}", "style": "primary"})
    if nav:
        rows.append(nav)
    rows.append([{"text": f"✏️ Save as: {tgt}"[:60], "callback_data": f"mpln|{pid}|{si}", "style": "primary"}])
    rows.append([{"text": "➕ Add all of this service", "callback_data": f"mpla|{pid}|{si}", "style": "danger"}])
    rows.append([{"text": "⬅️ Services", "callback_data": f"mplb|{pid}", "style": "primary"}])
    return txt, {"inline_keyboard": rows}


def multi_test(p):
    """Safe connection test (never allocates a number). Returns (ok, plain_text)."""
    if p.get("webhook_secret") and not (p.get("otp_path") or "").strip():
        q = len(_HOOK_QUEUES.get(multi_pid(p), []))
        return True, ("Webhook mode - nothing to poll.\nCopy this URL into the panel's webhook setting (BOT API > Webhook):\n" + multi_hook_url(p) +
                      f"\nStatus: {p.get('status')} | waiting in queue: {q}\nTip: set PUBLIC_URL to your bot's public address if the URL above shows YOUR-BOT.\n\n" + hook_log_text(p))
    if not (p.get("base_url") or "").strip():
        return False, "Please set Base URL first!"
    if not (p.get("otp_path") or "").strip():
        return False, "Please set OTP Path first!"
    data, err = multi_http(p, "GET", p.get("otp_path"), timeout=15)
    if data is None:
        return False, f"Connection failed: {err}"
    items = multi_extract_otps(p, data)
    lines = [f"Connected. OTP rows parsed: {len(items)}"]
    if items:
        s0 = items[0]
        lines.append(f"Sample: +{s0['number']} | {s0['otp']} | {s0['message'][:80]}")
    else:
        lines.append("No OTPs in queue right now (or list keys don't match the response).")
        lines.append("Raw: " + json.dumps(data)[:200])
    if (p.get("ranges_path") or "").strip():
        live, lerr = multi_fetch_live(p)
        lines.append(f"Live ranges: {len(live)}" if live is not None else f"Live ranges: {lerr}")
    return True, "\n".join(lines)


def multi_panel_text(p):
    key = p.get("api_key", "") or ""
    masked = (key[:4] + "****" + key[-4:]) if len(key) > 8 else ("****" if key else "None")
    e = lambda v: html.escape(str(v)) if v else "None"
    return (f"⚙️ <b>Configure {html.escape(p['name'])}</b>\n\n"
            f"<b>Type:</b> {p['type']} ({html.escape(str(p.get('preset', 'custom')))})\n"
            f"<b>Status:</b> {'🟢 Monitoring' if p.get('status') == 'ON' else '🔴 Stopped'}\n"
            f"<b>Base URL:</b> <code>{e(p.get('base_url'))}</code>\n"
            f"<b>API Key:</b> <code>{html.escape(masked)}</code>\n"
            f"<b>Auth Header:</b> <code>{e(p.get('auth_header'))}</code>\n"
            + (f"<b>GetNum:</b> <code>{html.escape((p.get('getnum_method') or 'POST'))} {e(p.get('getnum_path'))}</code>\n"
               if (p.get("getnum_path") or "").strip() else "<b>Mode:</b> OTP only - numbers come from your Local Batches\n")
            + (f"<b>OTP Path:</b> <code>{e(p.get('otp_path'))}</code>\n" if (p.get("otp_path") or "").strip() else "")
            + (f"<b>Webhook URL:</b>\n<code>{html.escape(multi_hook_url(p))}</code>" if p.get("webhook_secret") else "")).rstrip()


MP_CB_PREFIXES = ("add_multi_panel", "mpnew_", "mpf_", "mpadv_", "mptpl_", "mptpa_", "mps|", "mpadd|", "mpsv|",
                  "mpaa|", "mpac|", "mpcn|", "mpar|", "mpdr|", "mpds|", "mpdc|", "mplive|", "mplb|", "mpls|", "mpln|", "mpltg|", "mplraw|", "mplr|", "mpla|", "mplall|", "mphook_", "mphookn_", "manage_multi_panels", "list_del_multi")


def multi_clean_range(text):
    return re.sub(r"[^0-9A-Za-z*+]", "", str(text or "")).lstrip("+")


def multi_add_range(pid, srv, cnt, rng):
    rng = multi_clean_range(rng)
    if not rng:
        return False
    lst = multi_store(pid).setdefault(srv, {}).setdefault(cnt, [])
    if rng not in lst:
        lst.append(rng)
    return True



def range_options(service, country):
    """📡 একটা Service+Country-তে ইউজার কোন কোন Range বেছে নিতে পারবে (Local stock না থাকলে)।
    শুধু সেই source-গুলোই ধরা হয় যেগুলো এখন সত্যিই কাজ করছে (Nexa key আছে / VoltX-YEHUB panel ON আছে / YEHUB country enabled)।
    রিটার্ন: [{"src": "nexa"|"voltx"|"yehub", "range": str}, ...] — ক্রম সবসময় একই (Nexa → VoltX → YEHUB)।"""
    bs = bot_settings
    opts = []
    if bs.get("nexa_keys"):
        for r in bs.get("nexa_services", {}).get(service, {}).get(country) or []:
            opts.append({"src": "nexa", "range": str(r)})
    panels = bs.get("panels", [])
    if any(p.get("type") == "VoltX Panel" and p.get("status") == "ON" and p.get("base_url") and p.get("api_key") for p in panels):
        for r in bs.get("voltx_services", {}).get(service, {}).get(country) or []:
            opts.append({"src": "voltx", "range": str(r)})
    y_cfg = bs.get("yehub_services", {}).get(service, {}).get(country)
    if isinstance(y_cfg, dict) and y_cfg.get("enabled", True) and any(
            p.get("type") == "YEHUB Panel" and p.get("status") == "ON" and p.get("api_key") and p.get("allocate_url") for p in panels):
        for r in yehub_range_ids(y_cfg):
            opts.append({"src": "yehub", "range": r})
    for _mp in multi_active_panels():
        _pid = multi_pid(_mp)
        for r in (multi_store(_pid, False).get(service, {}).get(country) or []):
            opts.append({"src": "mp", "pid": _pid, "range": str(r)})
    return opts


def range_label(opt):
    r = str(opt["range"]).strip()
    return f"Range {r}" if opt["src"] == "yehub" else "+" + r.lstrip("+")


def voltx_allocate_number(getnum_url, headers_vx, prefix):
    """📞 VoltX থেকে একটা নাম্বার নেয়। রিটার্ন: (num_str | None, error_msg | None)।"""
    try:
        rid = str(prefix).replace("X", "").replace("*", "").strip()
        res_vx = requests.post(getnum_url, json={"rid": rid}, headers=headers_vx, timeout=20)
        if res_vx.status_code != 200:
            return None, f"VoltX API Error (HTTP {res_vx.status_code})"
        vx_data = res_vx.json()
        if vx_data.get("meta", {}).get("code") == 200 and vx_data.get("data"):
            num_data = vx_data["data"]
            raw_num = num_data.get("full_number") or num_data.get("no_plus_number") or ""
            if raw_num:
                return str(raw_num).replace("+", "").strip(), None
            return None, "VoltX: response এ নাম্বার field নেই"
        return None, vx_data.get("meta", {}).get("message", "No number available")
    except Exception as e:
        return None, f"VoltX connection failed: {str(e)[:150]}"


def _cc_removed_in_message(call):
    """True when the message being edited currently shows numbers WITHOUT the country code (its button is 'ADD CC')."""
    try:
        rows = ((call.get("message") or {}).get("reply_markup") or {}).get("inline_keyboard") or []
    except Exception:
        return False
    return any(str(b.get("callback_data", "")).startswith("rm_cc_off|||") for r in rows for b in r if isinstance(b, dict))


def _cc_apply_removed(kb_rows, service, country):
    """Same result as tapping 'Remove CC' on a fresh keyboard (same logic as the toggle button): strip the calling code from the
    number buttons and turn the toggle into 'ADD CC'."""
    flags_all = bot_settings.get("premium_flags", {})
    num_re = re.compile(r"^(\D*?)\s*\+?(\d{7,})$")

    def split(t):
        m = num_re.match(str(t).strip())
        return ((m.group(1) + " " if m.group(1) else ""), m.group(2)) if m else (None, None)
    calling_code = None
    for code, fd in flags_all.items():
        if _norm_key(fd.get("name", "")) == _norm_key(country) or str(fd.get("iso", "")).upper() == str(country).upper():
            calling_code = code
            break
    if not calling_code:
        sorted_codes = sorted(flags_all.keys(), key=len, reverse=True)
        for row in kb_rows:
            for b in row:
                _, d = split(b.get("text", ""))
                if d:
                    for c_ in sorted_codes:
                        if d.startswith(c_):
                            calling_code = c_
                            break
                if calling_code:
                    break
            if calling_code:
                break
    if not calling_code:
        return kb_rows
    new = []
    for row in kb_rows:
        nr = []
        for btn in row:
            b = dict(btn)
            cb = b.get("callback_data", "")
            if cb.startswith("rm_cc_on|||"):
                b["text"] = "➕ ADD CC"
                b["callback_data"] = "rm_cc_off|||" + cb.split("|||", 1)[1]
            else:
                pref, d = split(b.get("text", ""))
                if d and d.startswith(calling_code):
                    stripped = d[len(calling_code):]
                    b["text"] = f"{pref}{stripped}"
                    if "copy_text" in b:
                        b["copy_text"] = {"text": stripped}
            nr.append(b)
        new.append(nr)
    return new


def build_assigned_kb(service, country, nums, ridx=None, cc_removed=False):
    """⌨️ Nexa-বহির্ভূত source (VoltX/YEHUB) থেকে এক বা একাধিক নাম্বার দেওয়ার keyboard — Local flow-এর মতোই।"""
    flags_db = bot_settings.get("premium_flags", {})
    kb = []
    for num_str in nums:
        display_num = num_str if str(num_str).startswith("+") else f"+{num_str}"
        _, iso = get_flag_and_code(num_str)
        emoji_id_flag, flag_char = "5780471598922337683", "🌍"
        for fd in flags_db.values():
            if fd.get("iso") == iso:
                if str(fd.get("id", "")).isdigit(): emoji_id_flag = fd["id"]
                flag_char = fd.get("char", "🌍")
                break
        kb.append([{"text": f"{flag_char} {display_num}", "icon_custom_emoji_id": emoji_id_flag, "copy_text": {"text": display_num}, "style": "primary"}])
    kb.append([{"text": "🔄 Change Number", "icon_custom_emoji_id": "5420155432272438703", "callback_data": f"c_n_{service}_{country}" + (f"_{ridx}" if ridx is not None else ""), "style": "danger"}])
    kb.append([{"text": "🌍 Change Country", "icon_custom_emoji_id": "5780471598922337683", "callback_data": f"g_s_{service}", "style": "success"}])
    if menu_button_on("remove_cc"):
        kb.append([{"text": "🚫 Remove CC", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"rm_cc_on|||{service}|||{country}", "style": "danger"}])
    kb.append([{"text": "📢 Otp Group", "icon_custom_emoji_id": "5190447043545438788", "url": bot_settings["otp_link"], "style": "primary"}])
    for c_b in bot_settings["custom_messages"].get("get_number", {}).get("buttons", []):
        b_copy = c_b.copy()
        if "style" not in b_copy: b_copy["style"] = "primary"
        kb.append([b_copy])
    if cc_removed:               # the user had 'Remove CC' ON before pressing Change Number -> keep it ON
        kb = _cc_apply_removed(kb, service, country)
    return {"inline_keyboard": kb}


def parse_yehub_response(data, kind="allocate"):
    """🧩 YEHUB Allocate Number response parser — আসল ডকুমেন্টেশন থেকে নিশ্চিত করা ফরম্যাট:
    {"success": true, "data": {"full_number": "+88012345", "national_number": "88012345", ...}}
    ব্যর্থ হলে {"success": false, "message"/"error": "..."} ধরনের কিছু আসবে বলে ধরা হয়েছে (এটাও নিশ্চিত না, তবে safe fallback)।
    number আগে data.full_number থেকে নেওয়া হয় (+ সহ), না পেলে data.national_number থেকে।"""
    if not isinstance(data, dict):
        return False, None, "YEHUB: unexpected (non-object) response."

    is_error = False
    if "success" in data and data["success"] in (False, "false", 0, "0"):
        is_error = True
    if str(data.get("status", "")).lower() in ("error", "failed", "fail"):
        is_error = True

    err_msg = data.get("message") or data.get("error") or data.get("msg")

    if is_error:
        return False, None, str(err_msg or "YEHUB: allocation failed (no number available or invalid range_id).")

    inner = data.get("data") if isinstance(data.get("data"), dict) else {}
    num = (inner.get("full_number") or inner.get("national_number")
           # 🛟 নিচের candidate গুলো fallback — কখনো response ফরম্যাট বদলালে তবু কাজ করার জন্য
           or data.get("full_number") or data.get("national_number")
           or data.get("number") or data.get("phone") or data.get("phone_number") or data.get("msisdn")
           or inner.get("number") or inner.get("phone") or inner.get("msisdn"))
    if num:
        return True, str(num).strip(), None
    if err_msg:
        return False, None, str(err_msg)
    return False, None, "YEHUB: success=true কিন্তু data.full_number/national_number পাওয়া যায়নি।"


def parse_yehub_otp(data):
    """🧩 YEHUB "Get Success Logs & OTP" response parser — আসল ডকুমেন্টেশন থেকে নিশ্চিত করা ফরম্যাট (GET /api/user_numbers, শেষ ৫০টা লগ):
    {"success": true, "logs": [{"number": "8801...", "otp_code": "123456", "full_message": "Your code is 123456", "time": "2026-06-24 11:30:00 AM"}]}
    রিটার্ন: [{"number":..., "otp":..., "message":..., "id":...}, ...] — id হিসেবে number+otp_code+time মিলিয়ে ব্যবহার হয় (কোনো আলাদা log-id নেই),
    তাই আগের ৫০টার সাথে ডুপ্লিকেট থাকলে সেটা আবার নতুন করে ধরা পড়বে না।"""
    items = []
    if not isinstance(data, dict):
        return items
    logs = data.get("logs") if isinstance(data.get("logs"), list) else \
           (data.get("data") if isinstance(data.get("data"), list) else \
            data.get("otps") if isinstance(data.get("otps"), list) else \
            data.get("messages") if isinstance(data.get("messages"), list) else \
            data.get("sms") if isinstance(data.get("sms"), list) else None)
    if logs is None and (data.get("number") or data.get("full_message") or data.get("otp_code")):
        logs = [data]
    for item in (logs or []):
        if not isinstance(item, dict):
            continue
        num = item.get("number") or item.get("phone") or item.get("msisdn") or ""
        msg_body = str(item.get("full_message") or item.get("message") or item.get("sms") or item.get("text") or "")
        otp_code = item.get("otp_code") or item.get("otp") or item.get("code") or extract_otp_code(msg_body)
        time_stamp = str(item.get("time") or "")
        uid = str(item.get("id") or item.get("otp_id") or item.get("sms_id") or f"{num}_{otp_code}_{time_stamp}")
        if num and (otp_code or msg_body):
            items.append({"number": str(num), "otp": otp_code, "message": msg_body, "id": uid})
    return items


def _nexa_country_for_range(service, rng):
    for cnt, ranges in bot_settings.get("nexa_services", {}).get(service, {}).items():
        if rng in ranges:
            return cnt
    return None

def get_otp_reward_for_number(num, iso=None, fallback=None):
    """🎯 OTP এলে আগে দেখে নাম্বারটা কোন Service+Country লিস্ট থেকে নেওয়া হয়েছিল, ঠিক ওই লিস্টের reward দেয়।
    (নাম্বারের source জানা না থাকলে — যেমন আগের assign করা নাম্বার — fallback নামগুলো দিয়ে খোঁজে।)"""
    src = lookup_number_source(num)
    if src:
        print(f"🎯 [REWARD] number source found -> service='{src['service']}' country='{src['country']}'")
        return get_otp_reward(src["service"], country_name=src["country"])
    print(f"🎯 [REWARD] number source not recorded for {num}, using fallback names")
    return get_otp_reward(fallback, iso=iso)


def _reward_source_exists(svc_norm, cty_norm=None):
    """এই service (এবং দেশ) এখনো কোনো source এ আছে কিনা — Local batch / Nexa / VoltX।"""
    for b in number_batches.values():
        if _norm_key(b.get("service", "")) == svc_norm and (cty_norm is None or _norm_key(b.get("country", "")) == cty_norm):
            return True
    for store in ("nexa_services", "voltx_services", "yehub_services"):
        for srv, cnts in bot_settings.get(store, {}).items():
            if _norm_key(srv) == svc_norm:
                if cty_norm is None:
                    return True
                if any(_norm_key(c) == cty_norm for c in cnts):
                    return True
    if multi_has_service(svc_norm, cty_norm):
        return True
    return False

def cleanup_rewards(service, country=None):
    """🧹 কোনো service/country ডিলিট হলে তার saved reward key ও অটো মুছে দেয় (যদি অন্য কোনো source এ ওই service+country না থাকে)।"""
    rewards = bot_settings.get("service_country_rewards", {})
    sn = _norm_key(service)
    cn = _norm_key(country) if country else None
    removed = []
    for k in list(rewards.keys()):
        if "|" not in k:
            continue
        ks, kc = k.split("|", 1)
        if ks != sn or (cn is not None and kc != cn):
            continue
        if _reward_source_exists(ks, kc):
            continue
        del rewards[k]
        removed.append(k)
    if removed:
        print(f"🧹 [REWARD] auto-removed reward keys: {removed}")
    return removed

def stale_reward_keys():
    """Saved reward আছে কিন্তু ওই Service+Country এর কোনো source এখন আর নেই।"""
    out = []
    for k in bot_settings.get("service_country_rewards", {}):
        if "|" in k:
            ks, kc = k.split("|", 1)
            if not _reward_source_exists(ks, kc):
                out.append(k)
    return sorted(out)


def reward_service_candidates(*names, msg_text=None):
    """OTP এলে reward খোঁজার জন্য service নামের ordered তালিকা বানায় (সবই exact-match এ ব্যবহার হবে)।
    ক্রম: দেওয়া নামগুলো (panel/app নাম) -> SMS থেকে detect করা service -> সেই service এর alias (যেমন FACEBOOK -> META, FB)।"""
    out, seen = [], set()
    def _add(n):
        if not n:
            return
        nk = _norm_key(n)
        if nk and nk not in seen:
            seen.add(nk)
            out.append(n)
    for n in names:
        _add(n)
    detected = detect_service(msg_text) if msg_text else None
    _add(detected)
    if detected:
        for kw in SERVICE_SMS_KEYWORDS.get(detected.lower(), []):
            if kw.isascii() and len(kw) >= 2:
                _add(kw)
    return out


def get_otp_reward(service, iso=None, country_name=None):
    """🎯 প্রতিটা Service + Country combination এর জন্য আলাদা OTP reward — Admin Panel > System Settings > Country Rewards থেকে সেট করা যায়।
    `service` একটা নাম অথবা একাধিক candidate নামের list হতে পারে; ক্রমানুসারে হুবহু (exact) key খোঁজা হয়।
    কোনোটাই না মিললে global 'otp_reward' এ ফিরে যায়।"""
    rewards = bot_settings.get("service_country_rewards", {})
    if not country_name and iso:
        country_name = _country_name_from_iso(iso)
    default_val = float(bot_settings.get("otp_reward", 0.0))

    raw_cands = list(service) if isinstance(service, (list, tuple, set)) else [service]
    cands, seen = [], set()
    for sv in raw_cands:
        nk = _norm_key(sv) if sv else ""
        if nk and nk not in seen:
            seen.add(nk)
            cands.append(sv)

    if cands and country_name:
        c_norm = _norm_key(country_name)
        for sv in cands:
            key = f"{_norm_key(sv)}|{c_norm}"
            if key in rewards:
                try:
                    matched_val = float(rewards[key])
                    print(f"🎯 [REWARD] service='{sv}' iso='{iso}' country='{country_name}' key='{key}' -> MATCHED custom reward {matched_val} (default is {default_val})")
                    return matched_val
                except Exception:
                    pass
        print(f"🎯 [REWARD] tried services={cands} iso='{iso}' country='{country_name}' -> NO custom reward found, using default {default_val}. (Saved keys: {list(rewards.keys())})")
    else:
        print(f"🎯 [REWARD] service='{service}' iso='{iso}' country_name could not be resolved -> using default {default_val}")
    return default_val


def _phone_tap_to_copy(raw, phone):
    """Replace every {phone} in an OTP-receive template by <code>number</code> (one tap copies it in Telegram).
    Already inside <code>/<pre>? then it stays plain (code inside code is rejected by Telegram). {phone_plain} = never wrapped."""
    plain = html.escape(str(phone))
    out, pos = [], 0
    for m in re.finditer(r"\{phone\}", raw):
        before = raw[:m.start()]
        inside = before.count("<code>") + before.count("<pre>") > before.count("</code>") + before.count("</pre>")
        out.append(raw[pos:m.start()])
        out.append(plain if inside else f"<code>{plain}</code>")
        pos = m.end()
    out.append(raw[pos:])
    return "".join(out).replace("{phone_plain}", plain)


def build_otp_notify_msg(service, iso, phone, reward):
    """👤 ইউজারকে OTP পাওয়ার notification — Admin Panel > Menu Design > Edit OTP Notify থেকে customize করা যায় (forward group এর মেসেজ আলাদা, এটা শুধু owner এর inbox এর জন্য)।"""
    c_msg = bot_settings.get("custom_messages", {}).get("otp_notify", {})
    country_name = _country_name_from_iso(iso) or (iso or "Unknown")
    flag_html = get_flag_info_html(phone)
    raw = c_msg.get("text") or DEFAULT_CUSTOM_MESSAGES.get("otp_notify", {}).get("text", "{flag} {country} {service}\n📱 {phone}\n💰 +{reward} {currency}")
    _ev = otp_emoji_vars()
    txt = (_phone_tap_to_copy(raw, phone).replace("{phone_emoji}", _ev["phone_emoji"]).replace("{reward_emoji}", _ev["reward_emoji"])
              .replace("{flag}", flag_html)
              .replace("{country}", country_name)
              .replace("{service}", str(service))
              .replace("{reward}", str(reward))
              .replace("{currency}", get_currency()))
    return render_body_text(txt)


def _kb_number_ctx(rows):
    """True when this keyboard is a 'number assigned' screen (has Change Number / Remove CC / Add CC) -> its copy-text buttons are NUMBERS, not OTP codes."""
    try:
        for r in rows or []:
            for b in r:
                cb = str(b.get("callback_data", "")) if isinstance(b, dict) else ""
                if cb.startswith("c_n_") or cb.startswith("rm_cc_on|||") or cb.startswith("rm_cc_off|||"):
                    return True
    except Exception:
        pass
    return False


def _button_category(btn_or_text, number_ctx=False):
    """🎯 বাটন দেখে বুঝে নেয় এটা কোন category — Custom Color সেট করার সময় প্রতিটা বাটনকে আলাদাভাবে চেনার জন্য।
    callback_data দিয়ে চেনা category-গুলো (change_number, change_country, remove_cc, otp_group) টেক্সট বদলে গেলেও (ভাষা/টগল) ঠিক থাকে।"""
    if isinstance(btn_or_text, dict):
        text, cb = btn_or_text.get("text", ""), btn_or_text.get("callback_data", "")
    else:
        text, cb = btn_or_text, ""
    if cb.startswith("c_n_"): return "change_number"
    if cb.startswith("rm_cc_on|||"): return "remove_cc"      # button currently says "Remove CC"
    if cb.startswith("rm_cc_off|||"): return "add_cc"        # after toggling it says "ADD CC" (own colour now)
    if cb.startswith("g_s_") and "CHANGE COUNTRY" in str(text or "").upper(): return "change_country"   # same callback as the service buttons -> tell them apart by label
    # ---- callback based (stays correct even if the label is renamed / translated)
    if cb.startswith("bcx|"): return "menu_action"
    if cb.startswith("g_s_") or cb.startswith("nx_srv|||"): return "service_pick"
    if cb.startswith("g_c_"): return "country_pick"
    if cb == "close_msg": return "close"
    if cb in ("cancel_state", "cancel_2fa"): return "cancel"
    if cb == "set_wallet_addr": return "set_wallet"
    if cb == "profile_withdraw": return "withdraw"
    if cb in ("refresh_traffic", "top_users_lb_refresh"): return "refresh"
    if isinstance(btn_or_text, dict) and btn_or_text.get("copy_text"):
        core = re.sub(r"^[^A-Za-z0-9]+", "", str(text or "")).strip()
        # 🔢 assigned-number buttons ("🇮🇱 +972...", or digits only after Remove CC) were being mistaken for OTP codes
        if re.search(r"\+\d[\d\s\-]{5,}", str(text or "")): return "number"
        if number_ctx and re.fullmatch(r"\d[\d\s]{4,}", core): return "number"
        if re.fullmatch(r"[\d\s\-]{3,14}", core): return "otp_code"
        if core.upper() in {v.upper() for v in LANG_FULL_NAMES.values()} or core.upper() == "ENGLISH": return "language"
        if "COPY LINK" in core.upper(): return "copy_link"
    if not text:
        return None
    t = str(text).strip()
    if re.search(r'\+\d[\d\s\-]{5,}$', t):          # flag emoji in front of the number is fine now
        return "number"
    if number_ctx and re.fullmatch(r'\D*\d[\d\s]{4,}', t):
        return "number"
    tu = t.upper()
    nrm = re.sub(r"^[^A-Za-z0-9]+", "", t).strip().upper()
    if "CONTACT SUPPORT" in tu: return "contact_support"
    if "COPY LINK" in tu: return "copy_link"
    if "GET NUMBER" in tu: return "get_number"
    if "TRAFFIC" in tu: return "traffic"
    if "REFER" in tu: return "refer"
    if "PROFILE" in tu: return "profile"
    if "LEADERBOARD" in tu: return "leaderboard"
    if "WITHDRAWAL" in tu: return "withdrawal"
    if nrm in ("NEW CODE", "NEW SECRET", "TRY AGAIN"): return "new_code"
    if nrm.startswith("CLICK TO COPY"): return "copy_code"
    if "SUPPORT" in tu: return "support"
    if "VPN" in tu and "PROXY" in tu: return "vpn_proxy"
    if "ADMIN PANEL" in tu: return "admin_panel"
    if "CHANGE COUNTRY" in tu: return "change_country"
    if "OTP GROUP" in tu: return "otp_group"
    if "2FA" in tu: return "two_fa"
    if "SEARCH NUMBER" in tu: return "search_number"
    if "TOP USERS" in tu: return "top_users"
    if nrm in ("OTHER",): return "other"
    if nrm == "BACK" or tu.endswith(" BACK"): return "back"
    if nrm == "REFRESH": return "refresh"
    if nrm in ("TODAY", "WEEKLY", "ALL TIME"): return "lb_views"
    if nrm.startswith("SET WALLET"): return "set_wallet"
    if nrm == "WITHDRAW": return "withdraw"
    if nrm == "CLOSE": return "close"
    if nrm == "CANCEL": return "cancel"
    if nrm == "CHANNEL": return "channel"
    return None


CUSTOM_COLOR_CATEGORIES = [
    ("get_number", "🎁 GET NUMBER"),
    ("traffic", "📊 TRAFFIC"),
    ("refer", "👥 Refer"),
    ("profile", "👤 PROFILE"),
    ("leaderboard", "🏆 LEADERBOARD"),
    ("support", "🆘 SUPPORT"),
    ("vpn_proxy", "🛡 GET VPN PROXY"),
    ("admin_panel", "⚙️ Admin Panel"),
    ("number", "🔢 Number (assigned number)"),
    ("change_number", "🔄 Change Number"),
    ("change_country", "🌍 Change Country"),
    ("remove_cc", "🚫 Remove CC"),
    ("add_cc", "➕ ADD CC"),
    ("otp_group", "📢 Otp Group"),
    # ---- every other user-facing button
    ("two_fa", "🔑 2FA ONLINE"),
    ("other", "📂 OTHER"),
    ("search_number", "🔎 SEARCH NUMBER"),
    ("top_users", "🏅 TOP USERS"),
    ("back", "🔙 BACK"),
    ("refresh", "🔄 Refresh"),
    ("lb_views", "📅 Today / Weekly / All Time"),
    ("set_wallet", "✏️ Set Wallet Address"),
    ("withdraw", "💸 Withdraw"),
    ("withdrawal", "💸 WITHDRAWAL"),
    ("new_code", "🔄 New Code / New secret / Try Again (2FA)"),
    ("copy_code", "📋 Click to copy (2FA code)"),
    ("close", "❌ Close"),
    ("cancel", "🚫 Cancel"),
    ("copy_link", "🔗 COPY LINK"),
    ("contact_support", "💬 Contact Support"),
    ("channel", "📢 Channel"),
    ("otp_code", "🔢 OTP Code"),
    ("language", "🌐 Language"),
    ("service_pick", "🧩 Service buttons"),
    ("country_pick", "🗺 Country buttons"),
    ("menu_action", "⚡ Bot-action buttons"),
]
_CUSTOM_COLOR_LABELS = dict(CUSTOM_COLOR_CATEGORIES)

QUICK_PICK_BUTTON_LABELS = [
    "GET NUMBER", "TRAFFIC", "Refer", "PROFILE", "LEADERBOARD", "SUPPORT", "GET VPN PROXY",
    "Admin Panel", "Back", "Refresh", "Search Number", "Top Users", "Other",
    "Nexa Control", "Force Join System", "Admin Management", "OTP Group",
    "User Management", "Panel MANAGEMENT", "Premium Emoji", "Menu Design",
    "Test", "Cancel", "Withdraw", "Deposit", "2FA ONLINE",
    "Change Number", "Change Country", "Remove CC", "ADD CC",
    "NUMBER", "CHANNEL", "OTP Code", "Language", "Today / Weekly / All Time", "Set Wallet Address",
    "Contact Support", "COPY LINK", "Service buttons", "Country buttons", "Bot-action buttons",
]



def _apply_color_mode(markup):
    """🎨 Admin Panel > Color Settings এ সেট করা mode অনুযায়ী পুরো bot এর যেকোনো reply_markup এর button color runtime এ বদলে দেয়:
    - "on"      -> কোনো পরিবর্তন নাই, কোডে যেভাবে লেখা সেভাবেই রং দেখাবে (default/mixed)
    - "off"     -> সব বাটন থেকে color সরিয়ে দেয় (Telegram default grey রং)
    - "primary"/"success"/"danger" -> পুরো bot জুড়ে সব বাটন একটাই রং এ force করে (নীল/সবুজ/লাল)
    - "custom"  -> Admin Panel > Custom Colors এ প্রতিটা বাটন এর জন্য আলাদাভাবে সেট করা রং প্রয়োগ করে
    """
    if not markup:
        return markup
    mode = bot_settings.get("ui_color_mode", "on")
    if mode == "on":
        return markup
    rows = markup.get("inline_keyboard") or markup.get("keyboard")
    if not rows:
        return markup
    new_markup = copy.deepcopy(markup)
    is_inline = bool(new_markup.get("inline_keyboard"))
    new_rows = new_markup.get("inline_keyboard") or new_markup.get("keyboard")
    custom_colors = bot_settings.get("custom_button_colors", {}) if mode == "custom" else None
    num_ctx = _kb_number_ctx(new_rows)
    for row in new_rows:
        for btn in row:
            if not isinstance(btn, dict):
                continue
            # NOTE: Telegram does not echo "style" back on messages we edit later (Remove/Add CC toggle, Change Number) -> those buttons have NO
            # "style" key. Before, such buttons were skipped, so colours "didn't change". Inline buttons are now coloured whether or not they had a style.
            has_style = "style" in btn
            if mode == "off":
                btn.pop("style", None)
            elif mode in ("primary", "success", "danger"):
                if has_style or is_inline:
                    btn["style"] = mode
            elif mode == "custom":
                cat = _button_category(btn, num_ctx)
                if cat and cat in custom_colors:
                    if custom_colors[cat] == "default":
                        btn.pop("style", None)             # Telegram's own default look
                    elif has_style or is_inline:
                        btn["style"] = custom_colors[cat]
    return new_markup


def _norm_button_label(text):
    """🖼 যেকোনো বাটনের টেক্সট থেকে emoji/symbol বাদ দিয়ে মূল লেখাটুকু বের করে আনে — Custom Button Icon মেলানোর জন্য (case-insensitive)।"""
    if not text:
        return ""
    t = re.sub(r'^[^A-Za-z0-9]+', '', str(text)).strip()
    return t.upper()


def _strip_leading_symbol(text):
    """বাটনের টেক্সটের শুরুর emoji/symbol বাদ দিয়ে শুধু মূল লেখাটুকু রাখে (case অপরিবর্তিত) — Free emoji নতুন করে prefix বসানোর আগে পুরনোটা সরানোর জন্য।"""
    if not text:
        return ""
    return re.sub(r'^[^A-Za-z0-9]+', '', str(text)).strip()


FREE_EMOJI_PATTERN = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U00002190-\U000021FF"
    "\U00002B00-\U00002BFF"
    "\U0001F900-\U0001F9FF"
    "\U0000FE0F"
    "\U0000200D"
    "]+", flags=re.UNICODE
)


def _apply_button_icon_overrides(markup):
    """🖼 Admin Panel > Button Icons এ সেভ করা প্রতিটা বাটনের custom icon — বাটনের টেক্সট মিলিয়ে যেখানেই সেই বাটন ব্যবহার হয় সব জায়গায় বসিয়ে দেয়।
    দুই ধরনের override সাপোর্ট করে:
    - Premium emoji -> icon_custom_emoji_id ফিল্ডে বসে (বাটনের পাশের আসল icon)
    - Free emoji -> icon_custom_emoji_id এ বসে না (Telegram এ সেটা numeric ID ছাড়া কাজ করে না), তার বদলে বাটনের টেক্সটের শুরুতে emoji-টা বসিয়ে দেওয়া হয়, যাতে পুরো মেসেজ ভেঙে না যায়।
    """
    overrides = bot_settings.get("custom_button_icons", {})
    if not markup or not overrides:
        return markup
    rows = markup.get("inline_keyboard") or markup.get("keyboard")
    if not rows:
        return markup
    new_markup = copy.deepcopy(markup)
    new_rows = new_markup.get("inline_keyboard") or new_markup.get("keyboard")
    _num_ctx = _kb_number_ctx(new_rows)
    for row in new_rows:
        for btn in row:
            if not isinstance(btn, dict) or btn.get("_ic"):
                continue
            label = _norm_button_label(btn.get("text", ""))
            ov = overrides.get(label)
            if not ov:
                cat = _button_category(btn, _num_ctx)
                if cat:
                    ov = overrides.get(_norm_button_label(_CUSTOM_COLOR_LABELS.get(cat, "")))
            if not ov:
                continue
            if isinstance(ov, dict):
                if ov.get("type") == "free" and ov.get("char"):
                    core = _strip_leading_symbol(btn.get("text", ""))
                    btn["text"] = f"{ov['char']} {core}".strip()
                    btn.pop("icon_custom_emoji_id", None)
                elif ov.get("type") == "premium" and str(ov.get("id", "")).isdigit():
                    btn["icon_custom_emoji_id"] = ov["id"]
            elif str(ov).isdigit():
                # পুরনো ফরম্যাট (শুধু ID স্ট্রিং) — backward compatible
                btn["icon_custom_emoji_id"] = ov
    return new_markup


# ==========================================
# 🌟 Premium Emoji Mode — Flags/Services .txt upload করলে ON, মুছলে OFF (সাধারণ emoji ফিরে আসে)
# ==========================================
def premium_emoji_active():
    return bool(bot_settings.get("premium_emoji_on", False))

def _tg_emoji(char, eid):
    return f'<tg-emoji emoji-id="{eid}">{char}</tg-emoji>'

def _custom_premium_ids_exist():
    """ডিফল্টের বাইরে admin এর upload করা কোনো premium emoji ID আছে কিনা।"""
    for d in bot_settings.get("premium_flags", {}).values():
        if d.get("id"):
            return True
    for k, d in bot_settings.get("premium_apps", {}).items():
        if d.get("id") and d.get("id") != DEFAULT_PREMIUM_APPS.get(k, {}).get("id"):
            return True
    return False

def _app_char_for_service(text):
    s_up = str(text).upper().strip()
    for app_key, d in bot_settings.get("premium_apps", {}).items():
        if s_up == app_key or s_up in app_key or app_key in s_up:
            return d.get("char", "")
    return ""

def _drop_bad_icon_ids(markup):
    """🛟 শেষ সুরক্ষা: Telegram-এ icon_custom_emoji_id শুধু সংখ্যার string হতে পারে। খালি ("") বা ভুল মান থাকলে পুরো keyboard reject হয়ে
    সব বাটন কাজ করা বন্ধ হয়ে যায় — তাই পাঠানোর আগে এমন icon শুধু সেই বাটন থেকে সরিয়ে দেওয়া হয় (বাটনটা সাধারণ emoji/টেক্সট নিয়ে থাকে)।"""
    if not isinstance(markup, dict):
        return markup
    for key in ("inline_keyboard", "keyboard"):
        rows = markup.get(key)
        if not rows:
            continue
        bad = any(isinstance(b, dict) and "icon_custom_emoji_id" in b and not str(b.get("icon_custom_emoji_id", "")).isdigit()
                  for row in rows for b in row)
        if not bad:
            continue
        markup = copy.deepcopy(markup)
        for row in markup[key]:
            for b in row:
                if isinstance(b, dict) and "icon_custom_emoji_id" in b and not str(b.get("icon_custom_emoji_id", "")).isdigit():
                    b.pop("icon_custom_emoji_id", None)
    return markup


def _strip_unverified_icons(markup):
    """🛟 Global safety net: Telegram-এ icon_custom_emoji_id (flag/service ছাড়াও Change Country, GET NUMBER, Admin Panel — বটের সব বাটনের icon)
    রেন্ডার হয় শুধু bot owner-এর Telegram Premium থাকলে (বা bot-এর Fragment username কেনা থাকলে)। যতক্ষণ না Test Premium দিয়ে সেটা verify হয়,
    ততক্ষণ কোনো icon_custom_emoji_id পাঠানো হয় না — নাহলে Telegram একটা generic/ভাঙা icon দেখায় (ঠিক যেভাবে স্ক্রিনশটে দেখা গিয়েছিল)।
    ডিফল্ট অবস্থায় (কখনো Test Premium না চালালে) safest ধরে নেওয়া হয়: icon পাঠানো হয় না, শুধু সাধারণ টেক্সট/emoji থাকে।"""
    if bot_settings.get("premium_verified") is True:
        return markup   # ✅ verified — icon_custom_emoji_id সব জায়গায় নিরাপদে থাকতে পারে
    if not markup or not markup.get("inline_keyboard"):
        return markup
    new_markup = copy.deepcopy(markup)
    for row in new_markup["inline_keyboard"]:
        for b in row:
            if isinstance(b, dict):
                b.pop("icon_custom_emoji_id", None)
    return new_markup


def _apply_premium_mode(markup):
    """🌟 বাটনের flag/service icon — Premium mode ON *এবং* Telegram সত্যিই verified (_prem_icons_ok) হলেই icon_custom_emoji_id থাকে;
    বাকি সব অবস্থায় (mode OFF, বা ON কিন্তু verify হয়নি) icon সরিয়ে সাধারণ emoji রাখা হয় — Telegram-এ generic/ভাঙা icon দেখানোর ঝুঁকি এড়াতে।"""
    if not markup:
        return markup
    rows = markup.get("inline_keyboard")
    if not rows:
        return markup
    flags = bot_settings.get("premium_flags", {})
    apps = bot_settings.get("premium_apps", {})
    flag_id_char = {d["id"]: d.get("char", "") for d in flags.values() if d.get("id")}
    app_ids = {d["id"] for d in apps.values() if d.get("id")}
    if not flag_id_char and not app_ids:
        return markup
    ok = _prem_icons_ok()
    new_markup = copy.deepcopy(markup)
    for row in new_markup["inline_keyboard"]:
        for b in row:
            if not isinstance(b, dict):
                continue
            icon = b.get("icon_custom_emoji_id")
            if not icon:
                continue
            is_flag = icon in flag_id_char
            is_app = icon in app_ids
            if not (is_flag or is_app):
                continue
            txt = b.get("text", "")
            if not ok:
                b.pop("icon_custom_emoji_id", None)
                cb = b.get("callback_data", "")
                if is_app and (cb.startswith("g_s_") or cb.startswith("nx_srv|||")):
                    ch = _app_char_for_service(txt)
                    if ch and not txt.startswith(ch):
                        b["text"] = f"{ch} {txt}"
            elif is_flag:
                ch = flag_id_char.get(icon, "")
                if ch and txt.startswith(ch):
                    b["text"] = txt[len(ch):].lstrip()
    return new_markup

def _premium_check(chat_id):
    """Telegram সত্যিই custom emoji গ্রহণ করছে কিনা যাচাই — বটে সবসময় ব্যবহৃত একটা স্থায়ী icon ID (✅ checkmark) দিয়ে টেস্ট মেসেজ পাঠিয়ে
    reply এর entities দেখে (তারপর মেসেজটা মুছে দেয়)। কোনো Flags/Apps upload ছাড়াই চলে — এটা bot owner-এর Premium overall কাজ করছে কিনা যাচাই করে,
    যা বটের সব বাটনের icon_custom_emoji_id (flag/service সহ Change Country, GET NUMBER ইত্যাদি) রেন্ডার হওয়ার পূর্বশর্ত।
    রিটার্ন: (True/False/None, বিবরণ)"""
    eid, ch = "5352694861990501856", "✅"
    res = send_message(chat_id, _tg_emoji(ch, eid) + " test")
    if not res.get("ok"):
        return None, f"টেস্ট মেসেজ পাঠানো যায়নি: {res.get('description', 'unknown error')}"
    ents = res.get("result", {}).get("entities", []) or []
    accepted = any(e.get("type") == "custom_emoji" for e in ents)
    try:
        delete_message(chat_id, res["result"]["message_id"])
    except Exception:
        pass
    bot_settings["premium_verified"] = accepted
    save_db()
    return accepted, ("Telegram premium emoji গ্রহণ করছে" if accepted else "Telegram premium emoji উপেক্ষা করছে")


# ==========================================
# Premium Emoji Database
# ==========================================
PEM = {
    "ok": '<tg-emoji emoji-id="5352694861990501856">✅</tg-emoji>',
    "no": '<tg-emoji emoji-id="6267000941547885720">❌</tg-emoji>',
    "warn": '<tg-emoji emoji-id="5336944168944047463">⚠️</tg-emoji>',
    "admin": '<tg-emoji emoji-id="5353032893096567467">📊</tg-emoji>',
    "user": '<tg-emoji emoji-id="5352861489541714456">👤</tg-emoji>',
    "file": '<tg-emoji emoji-id="5352721946054268944">📁</tg-emoji>',
    "rocket": '<tg-emoji emoji-id="5352597830089347330">🚀</tg-emoji>',
    "graph": '<tg-emoji emoji-id="5352877703043258544">📊</tg-emoji>',
    "money": '<tg-emoji emoji-id="5348469219761626211">💸</tg-emoji>',
    "gift": '<tg-emoji emoji-id="5420396762189831222">🎁</tg-emoji>',
    "msg": '<tg-emoji emoji-id="5337302974806922068">💬</tg-emoji>',
    "gear": '<tg-emoji emoji-id="5420155432272438703">⚙️</tg-emoji>',
    "link": '<tg-emoji emoji-id="5420517437885943844">🔗</tg-emoji>',
    "trash": '<tg-emoji emoji-id="5422557736330106570">🗑</tg-emoji>',
    "upload": '<tg-emoji emoji-id="5353001161878182134">📤</tg-emoji>',
    "world": '<tg-emoji emoji-id="5336972142066047577">🌐</tg-emoji>',
    "lock": '<tg-emoji emoji-id="5353022963132174959">🔐</tg-emoji>',
    "phone": '<tg-emoji emoji-id="4969841369850840381">📱</tg-emoji>',
    "num": '<tg-emoji emoji-id="5352862640592949843">🔢</tg-emoji>',
    "pin": '<tg-emoji emoji-id="5352922460897452503">📍</tg-emoji>',
    "star": '<tg-emoji emoji-id="5352552689983067014">✨</tg-emoji>',
    "hi": '<tg-emoji emoji-id="5353027129250453493">👋</tg-emoji>'
}

GLOBAL_BODY_EMOJIS = {
    "➖": "5870818207383686839", "🚫": "5334807341109908955", "😒": "5334763399299506604",
    "🖥": "5334880948259427772", "🌐": "5334590977837403844", "🌟": "5337102391244263212",
    "🕓": "5336983442125001376", "⌛": "4958503072801228000", "💬": "5337302974806922068",
    "🔐": "5337255927735163754", "🍏": "5337132498965010628", "❔": "5336850036145823599",
    "⚠️": "5336944168944047463", "🔥": "5337267511261960341", "💸": "5348469219761626211",
    "🥚": "5348390922507817684", "👨‍⚖": "5334763399299506604", "🐁": "5348494358205207761",
    "🧻": "5348486915026884464", "⚗": "5346311574221000149", "🛴": "5348075478634766440",
    "📊": "5353032893096567467", "🔢": "5352862640592949843", "👤": "5352861489541714456",
    "📁": "5352721946054268944", "🚀": "5352597830089347330", "💎": "5352838545826420397",
    "📍": "5352922460897452503", "👋": "5353027129250453493", "✅": "5352694861990501856",
    "1️⃣": "5352651766288652742", "2️⃣": "5355186458418257716", "3️⃣": "5352867219028091093",
    "4️⃣": "5352566657216714037", "5️⃣": "5353086880835474989", "6️⃣": "5354859211975071385",
    "7️⃣": "5352859127309707652", "8️⃣": "5352957533600389988", "9️⃣": "5353060913463204207",
    "🔤": "5352727417842606016", "📣": "5352980533150259581", "📤": "5353001161878182134",
    "✨": "5352552689983067014", "🔹": "5352638632278660622", "🎙": "5355102594886833928",
    "💴": "5352985330628730418", "📅": "5352585194295564660", "📴": "5352974971167611327",
    "✏️": "5395444784611480792", "📱": "5337132498965010628", "🔗": "5420517437885943844",
    "❌": "5420130255174145507", "⚙️": "5420155432272438703", "🫂": "5420145051336485498",
    "➕": "5420323438508155202", "🗑": "5422557736330106570", "🎁": "5420396762189831222",
    "➤": "5420618897898381296", "🏢": "5420156334215565595", "💳": "5190899075968441286",
    "📝": "5192739271886282680", "🛡": "5190447043545438788", "🤝": "5192805934073685937",
    "💰": "5190576863226933563", "👀": "5190645917711114179", "🕹": "5193100774988617665",
    "🟢": "5192812028632274956", "🧪": "5190781475468915802", "🎨": "5190751148704833975",
    "📂": "5257969839313526622", "🌍": "5780471598922337683", "📌": "5318986077455795572",
    "📢": "5789428375261023681", "🆔": "5352862640592949843", "📈": "5352877703043258544",
    "🔔": "5352980533150259581", "🏦": "5348469219761626211", "🧾": "5192739271886282680",
    "👨‍⚖️": "5334763399299506604"
}


# ==========================================================
# EMOJI & ICON TOOLS
#  - duplicate-emoji cleanup: a button that shows a premium icon does not also show the normal emoji in its text
#  - {e:ID} tokens: put a premium emoji into ANY template/text by its ID
#  - admin-editable "text emoji" map: which premium emoji replaces which normal emoji inside message text
#  - explicit button icons from layouts (#ID)
# ==========================================================
_EMO = (r"[\U0001F000-\U0001FAFF\u2190-\u21FF\u2300-\u23FF\u25A0-\u25FF\u2600-\u27BF\u2900-\u297F\u2B00-\u2BFF"
        r"\u2122\u2139\u203C\u2049\u3030\u303D\u3297\u3299\u00A9\u00AE]")
_LEAD_EMOJI_RE = re.compile(r"^(?:(?:[\U0001F1E6-\U0001F1FF]{2})|(?:[0-9#*]\uFE0F?\u20E3)|(?:" + _EMO +
                            r"[\uFE0F\u200D\U0001F3FB-\U0001F3FF]*(?:" + _EMO + r"[\uFE0F\U0001F3FB-\U0001F3FF]*)*))+[\s\u200d\ufe0f]*")


def _strip_leading_emoji(text):
    """'❌ Close' -> 'Close' (only real emoji are removed - '+9779..' or '893462' stay untouched; never returns an empty label)."""
    t = str(text or "")
    out = _LEAD_EMOJI_RE.sub("", t, count=1)
    return out if out.strip() else t


def _dedupe_icon_text(markup):
    """A button that already shows a premium icon (icon_custom_emoji_id) must not ALSO start with a normal emoji."""
    if not markup or bot_settings.get("premium_verified") is not True:
        return markup
    new = None
    for key in ("inline_keyboard", "keyboard"):
        rows = markup.get(key)
        if not rows:
            continue
        for ri, row in enumerate(rows):
            for bi, b in enumerate(row):
                if isinstance(b, dict) and str(b.get("icon_custom_emoji_id", "")).isdigit():
                    t = b.get("text", "")
                    nt = _strip_leading_emoji(t)
                    if nt != t:
                        if new is None:
                            new = copy.deepcopy(markup)
                        new[key][ri][bi]["text"] = nt
    return new if new is not None else markup


class _IconStr(str):
    """A button label that remembers an explicit icon id written in a layout (e.g. [channel#5368324170671202286])."""
    icon = None


def _mk_label(text, icon=None):
    s = _IconStr(text)
    s.icon = icon
    return s


def _apply_explicit_icon(btns, icon):
    """Layout-given icon (#ID): wins over the global Button Icons overrides (marked with the internal key _ic)."""
    if not icon or not str(icon).isdigit() or not _prem_icons_ok():
        return
    for b in btns:
        b["icon_custom_emoji_id"] = str(icon)
        b["_ic"] = 1


def _pop_internal_keys(markup):
    if not markup:
        return markup
    for key in ("inline_keyboard", "keyboard"):
        rows = markup.get(key)
        if rows and any(isinstance(b, dict) and "_ic" in b for row in rows for b in row):
            markup = copy.deepcopy(markup)
            for row in markup[key]:
                for b in row:
                    if isinstance(b, dict):
                        b.pop("_ic", None)
    return markup


def _finalize_markup(markup):
    """The one pipeline every outgoing keyboard goes through (colors -> icon overrides -> premium rules -> cleanup)."""
    if not markup:
        return markup
    return _pop_internal_keys(_drop_bad_icon_ids(_dedupe_icon_text(_strip_unverified_icons(
        _apply_premium_mode(_apply_button_icon_overrides(_apply_color_mode(markup)))))))


def _body_emoji_map():
    """Built-in text-emoji map + the admin's overrides ('' = keep that emoji plain)."""
    m = dict(GLOBAL_BODY_EMOJIS)
    for k, v in (bot_settings.get("custom_body_emojis") or {}).items():
        if v:
            m[k] = str(v)
        else:
            m.pop(k, None)
    return m


def _emoji_char_for_id(eid):
    for k, v in _body_emoji_map().items():
        if v == eid:
            return k
    for d in list(bot_settings.get("premium_flags", {}).values()) + list(bot_settings.get("premium_apps", {}).values()):
        if d.get("id") == eid and d.get("char"):
            return d["char"]
    return "⭐"


def _expand_emoji_tokens(text):
    """{e:5368324170671202286} or {e:ID:🔥} -> <tg-emoji ...> (the char after the ID is the fallback shown without premium)."""
    if "{e:" not in text:
        return text
    def sub(m):
        eid, fb = m.group(1), (m.group(2) or "").strip()
        return f'<tg-emoji emoji-id="{eid}">{fb or _emoji_char_for_id(eid)}</tg-emoji>'
    return re.sub(r"\{e:(\d{8,25})(?:[:|]([^}]{1,12}))?\}", sub, text)


def _valid_emoji_key(ch):
    """True only when the whole string is ONE normal emoji (⏳ ⌛ ✅ 1️⃣ 🇧🇩 👨‍⚖️ ...)."""
    ch = str(ch or "").strip()
    if not ch or len(ch) > 12:
        return False
    m = _LEAD_EMOJI_RE.match(ch)
    return bool(m) and m.end() == len(ch)


def parse_text_emoji_input(msg):
    """Admin message -> (normal_emoji, premium_id | '' , error). Accepts: a premium emoji alone, 'emoji <premium emoji>', 'emoji ID', 'emoji -'."""
    raw = (extract_premium_html(msg) or "").strip()
    m = re.match(r'^<tg-emoji emoji-id="(\d+)">(.*?)</tg-emoji>$', raw, re.S)
    if m and _valid_emoji_key(m.group(2)):
        return m.group(2).strip(), m.group(1), None
    m = re.match(r'^(\S+)\s+<tg-emoji emoji-id="(\d+)">.*?</tg-emoji>$', raw, re.S)
    if m and _valid_emoji_key(m.group(1)):
        return m.group(1), m.group(2), None
    m = re.match(r"^(\S+)\s+(\d{8,25})$", raw)
    if m and _valid_emoji_key(m.group(1)):
        return m.group(1), m.group(2), None
    m = re.match(r"^(\S+)\s+(?:-|off|plain)$", raw, re.I)
    if m and _valid_emoji_key(m.group(1)):
        return m.group(1), "", None
    return None, None, "format: send a premium emoji alone, or  ⏳ <premium emoji>,  or  ⏳ 5368324170671202286,  or  ⏳ -  (keep plain)"


DEFAULT_CUSTOM_MESSAGES = {
    "start": {"text": f"━━━━━━━━━━━━━━━━━━\n{PEM['star']} <b>WELCOME</b> {PEM['star']}\n━━━━━━━━━━━━━━━━━━\n\n{PEM['hi']} <b>Hello, and welcome aboard!</b>\n\n{PEM['rocket']} Get numbers in one tap\n{PEM['lock']} Receive your OTP instantly\n{PEM['money']} Earn rewards on every OTP\n{PEM['gift']} Refer friends &amp; earn more\n\n━━━━━━━━━━━━━━━━━━\n{PEM['pin']} <b>Choose an option from the menu below</b> 👇\n━━━━━━━━━━━━━━━━━━", "buttons": []},
    "get_number": {"text": f"{PEM['pin']} Select a service:", "buttons": []},
    "select_country": {"text": f"📌 Select a country for {{service}}:", "buttons": []}, 
    "search_number": {"text": f"{PEM['num']} <b>Search Number</b>\n\nEnter 3 to 9 digits to search for a number (e.g., 880, 9227373):", "buttons": []},
    "traffic": {"text": f"{PEM['graph']} <b>Traffic Overview</b>\n\n{PEM['ok']} Available Numbers: {{avail}}\n{PEM['rocket']} Assigned Numbers: {{assigned}}", "buttons": []},
    "refer": {"text": f"➖➖➖➖➖➖➖\n« {PEM['gift']} REFER & EARN »\n➖➖➖➖➖➖➖\n{PEM['link']} YOUR LINK:\n<code>{{ref_link}}</code>\n➖➖➖➖➖➖➖\n{PEM['user']} TOTAL REFERS: <b>{{total_ref}}</b>\n➖➖➖➖➖➖➖\n{PEM['money']} PER REFER: <b>{{ref_reward}} {{currency}}</b>\n➖➖➖➖➖➖➖", "buttons": []},
    "withdrawal": {"text": "➖➖➖➖➖➖➖\n《 😒 WITHDRAWAL 》\n➖➖➖➖➖➖➖\n👋 Total Otp: {total_otp}\n➖➖➖➖➖➖➖\n🫂 Total Reffer :{total_ref}\n➖➖➖➖➖➖➖\n📅 BALANCE: {bal} {currency}\n➖➖➖➖➖➖➖\n🔐 MINIMUM: {min_w} {currency}\n➖➖➖➖➖➖➖\nSELECT METHOD:", "buttons": []},
    "support": {"text": f"{PEM['msg']} Contact us for any help:", "buttons": []},
    "otp_notify": {"text": "{flag} <b>{country}</b>  {service} 🟢\n━━━━━━━━━━━━━━━\n{phone_emoji} <b>Number:</b> {phone}\n{reward_emoji} <b>Reward:</b> +{reward} {currency}\n━━━━━━━━━━━━━━━\n✅ <b>OTP Received Successfully</b>", "buttons": []},
    # ---- remaining main-menu screens (the default text is exactly what the bot already showed) ----
    "profile": {"text": "━━━━━━━━━━━━━━━\n《 👤 <b>MY PROFILE</b> 》\n━━━━━━━━━━━━━━━\n📛 <b>Name:</b> {name}\n🆔 <b>User ID:</b> <code>{user_id}</code>\n━━━━━━━━━━━━━━━\n"
                         "💰 <b>Balance:</b> {balance} {currency}\n👥 <b>Total Refers:</b> {total_refers}\n🎁 <b>Refer Income:</b> {refer_income} {currency}\n"
                         "🔢 <b>Total OTPs:</b> {total_otps}\n📅 <b>Today OTPs:</b> {today_otps}\n📍 <b>Wallet Address:</b>\n<code>{wallet}</code>\n━━━━━━━━━━━━━━━", "buttons": []},
    "leaderboard": {"text": "{board}", "buttons": []},
    "top_users": {"text": "{board}", "buttons": []},
    "two_fa": {"text": "━━━━━━━━━━━━━━━\n《 🔑 <b>ENTER 2FA KEY</b> 》\n━━━━━━━━━━━━━━━\n📝 <b>SEND YOUR 2FA SECRET KEY</b>\n━━━━━━━━━━━━━━━", "buttons": []},
    "vpn_proxy": {"text": "🛡 <b>GET VPN PROXY</b>\n\n👇 Tap the button below to open our proxy bot.", "buttons": []},
    "other": {"text": f"{PEM.get('pin','🗂')} <b>Other</b>", "buttons": []},
    "main_menu": {"text": "🏠 <b>Main Menu</b>", "buttons": []},
    # ---- the number-assigned header + emoji / button settings of the OTP messages ----
    "number_header": {"text": "{flag} {app_icon} <b>{country} Number Assigned:</b>\n\n┌───────────────┐\n│ ⏳ Waiting for OTP...\n└───────────────┘", "buttons": []},
    "otp_emoji_cfg": {"text": "# OTP মেসেজের emoji সেটিং (key=value)। *_icon = Premium emoji ID (ফাঁকা = সাধারণ emoji), *_emoji = সাধারণ emoji\n"
                              "# phone = OTP Receive-এ নাম্বারের আগে, reward = OTP Receive-এ reward-এর আগে, sms = OTP Group-এ SMS-এর আগে, lang = OTP Group-এ ভাষার আগে\n"
                              "phone_emoji=📞\nphone_icon=5318765591014678496\nreward_emoji=🪙\nreward_icon=5215420556089776398\n"
                              "sms_emoji=💬\nsms_icon=5314728308871570383\nlang_emoji=🔈\nlang_icon=5388632425314140043", "buttons": []},
    "otp_group_btn": {"text": "# OTP Group মেসেজের বাটন সেটিং (key=value)। ফাঁকা = আগের ডিফল্ট ডিজাইন।\n"
                              "# icon = Premium emoji ID, emoji = Premium বন্ধ থাকলে যে সাধারণ emoji, text = বাটনের লেখা ({otp} = কোড, {lang} = ভাষা)\n"
                              "channel_text=\nchannel_icon=\nchannel_emoji=\ncode_text={otp}\ncode_icon=5353022963132174959\ncode_emoji=🔐\n"
                              "getnumber_text=GET NUMBER\ngetnumber_icon=5352597830089347330\ngetnumber_emoji=🚀\nlang_text={lang}\nlang_icon=5336972142066047577\nlang_emoji=🌐", "buttons": []},
    "otp_notify_btn": {"text": "# OTP Receive (ইনবক্স) কোড-বাটন সেটিং (key=value)। ফাঁকা = আগের ডিফল্ট ডিজাইন।\n"
                               "# code_text = বাটনের লেখা ({otp} = কোড), code_icon = Premium emoji ID, code_emoji = সাধারণ emoji\n"
                               "code_text={otp}\ncode_icon=5353022963132174959\ncode_emoji=🔐", "buttons": []},
}

# ✨ পুরনো ডিফল্ট টেক্সট (যেগুলো admin নিজে এডিট করেননি) নতুন ডিজাইনে আপগ্রেড করার জন্য — এডিট করা কাস্টম টেক্সট কখনো বদলানো হয় না।
_LEGACY_DEFAULT_TEXTS = {
    "start": f"{PEM['hi']} Welcome! Please choose an option from the menu below:",
    "otp_notify": "{flag} {country} {service}→🟢\n📱 Phone: {phone}\n💰 Reward: +{reward} {currency}",
    "otp_group_btn": ("# OTP Group মেসেজের বাটন সেটিং (key=value)। ফাঁকা = আগের ডিফল্ট ডিজাইন।\n"
                      "# icon = Premium emoji ID, emoji = Premium বন্ধ থাকলে যে সাধারণ emoji, text = বাটনের লেখা ({otp} = কোড, {lang} = ভাষা)\n"
                      "channel_text=\nchannel_icon=\nchannel_emoji=\ncode_text=\ncode_icon=\ncode_emoji=\n"
                      "getnumber_text=\ngetnumber_icon=\ngetnumber_emoji=\nlang_text=\nlang_icon=\nlang_emoji="),
    "otp_notify_btn": ("# OTP Receive (ইনবক্স) কোড-বাটন সেটিং (key=value)। ফাঁকা = আগের ডিফল্ট ডিজাইন।\n"
                       "# code_text = বাটনের লেখা ({otp} = কোড), code_icon = Premium emoji ID, code_emoji = সাধারণ emoji\n"
                       "code_text=\ncode_icon=\ncode_emoji="),
}


def upgrade_legacy_default_messages():
    """সেভ করা ডেটায় এখনও পুরনো ডিফল্ট থাকলে (মানে কাস্টমাইজ করা হয়নি) সেটাকে নতুন ডিফল্ট ডিজাইনে বদলে দেয়।"""
    try:
        cms = bot_settings.get("custom_messages", {})
        changed = False
        # 📱 নতুন ডিফল্ট সার্ভিস (Instagram, TikTok) — সেভ করা ডেটায় না থাকলে যোগ হয়; আগে থেকে থাকলে (premium ID সহ) কিছুই বদলায় না।
        for _set_key in ("premium_apps", "emoji_apps_normal", "emoji_apps_premium"):
            _apps = bot_settings.get(_set_key)
            if not isinstance(_apps, dict) or (_set_key == "emoji_apps_premium" and not _apps):
                continue
            for _ak, _av in (("INSTAGRAM", {"char": "📸", "id": "", "name": "Instagram"}),
                             ("TIKTOK", {"char": "🎵", "id": "", "name": "TikTok"})):
                if _ak not in _apps:
                    _apps[_ak] = dict(_av)
                    changed = True
        for k, old_txt in _LEGACY_DEFAULT_TEXTS.items():
            cur = cms.get(k)
            if isinstance(cur, dict) and cur.get("text") == old_txt:
                cur["text"] = DEFAULT_CUSTOM_MESSAGES[k]["text"]
                changed = True
        if changed:
            save_db()
            print("✨ Default welcome/OTP designs upgraded to the new look.")
    except Exception as e:
        print(f"⚠️ default design upgrade skipped: {e}")

# placeholders each Menu Design text understands (shown in the editor)
MENU_DESIGN_HINTS = {
    "select_country": "{service}", "traffic": "{board} {total} {avail} {assigned}",
    "refer": "{ref_link} {total_ref} {ref_reward} {currency}", "withdrawal": "{total_otp} {total_ref} {bal} {min_w} {currency}",
    "otp_notify": "{phone_emoji} {reward_emoji} {flag} {country} {service} {phone} {phone_plain} {reward} {currency}  ({phone} = ট্যাপ করলে কপি, {phone_plain} = সাধারণ লেখা)",
    "number_header": "{country_label} {waiting_text} {flag} {app_icon} {country} {country_upper} {iso} {iso_part} {service}",
    "otp_emoji_cfg": "key=value lines: phone_emoji/phone_icon, reward_emoji/reward_icon, sms_emoji/sms_icon, lang_emoji/lang_icon (icon = Premium emoji ID)",
    "otp_group_btn": "key=value lines: channel_/code_/getnumber_/lang_ + text / icon / emoji  ({otp} = code). Empty = original design",
    "otp_notify_btn": "key=value lines: code_text ({otp}), code_icon (ID), code_emoji. Empty = original design",
    "profile": "{name} {user_id} {balance} {currency} {total_refers} {refer_income} {total_otps} {today_otps} {wallet}",
    "leaderboard": "{board} = the live ranking list. Keep it, and add your own text before/after it.",
    "top_users": "{board} = the live ranking list. Keep it, and add your own text before/after it.",
}


CM_CFG_KEYS = ("otp_emoji_cfg", "otp_group_btn", "otp_notify_btn")      # Menu Design entries that hold key=value settings


def cm_text(key):
    """Current Menu Design text of a key (falls back to the built-in default)."""
    t = ((bot_settings.get("custom_messages", {}) or {}).get(key) or {}).get("text")
    return t if t else (DEFAULT_CUSTOM_MESSAGES.get(key) or {}).get("text", "")


def parse_kv(text):
    out = {}
    for line in str(text or "").split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip().lower()] = v.strip()
    return out


def validate_kv(text, allowed):
    """-> error or None. Lines are key=value ('#' comments allowed); *_icon must be digits or empty."""
    for line in str(text or "").split("\n"):
        s_ = line.strip()
        if not s_ or s_.startswith("#"):
            continue
        if "=" not in s_:
            return f"'{s_[:30]}' key=value হতে হবে"
        k, _, v = s_.partition("=")
        k, v = k.strip().lower(), v.strip()
        if k not in allowed:
            return f"অচেনা key: {k}. ব্যবহারযোগ্য: {', '.join(allowed)}"
        if k.endswith("_icon") and v and not v.isdigit():
            return f"{k} শুধু Premium emoji ID (সংখ্যা) হবে"
    return None


OTP_EMOJI_KEYS = ("phone_emoji", "phone_icon", "reward_emoji", "reward_icon", "sms_emoji", "sms_icon", "lang_emoji", "lang_icon")
OTP_GROUP_BTN_KEYS = tuple(f"{p}_{f}" for p in ("channel", "code", "getnumber", "lang") for f in ("text", "icon", "emoji"))
OTP_NOTIFY_BTN_KEYS = ("code_text", "code_icon", "code_emoji")


def otp_emoji_vars():
    """{phone_emoji} {reward_emoji} {sms_emoji} {lang_emoji} - premium icon when set (falls back to the plain emoji)."""
    kv = parse_kv(cm_text("otp_emoji_cfg"))
    dflt = parse_kv(DEFAULT_CUSTOM_MESSAGES["otp_emoji_cfg"]["text"])
    out = {}
    for name in ("phone", "reward", "sms", "lang"):
        emo = kv.get(f"{name}_emoji") or dflt.get(f"{name}_emoji", "")
        icon = kv.get(f"{name}_icon", "")
        out[f"{name}_emoji"] = f"{{e:{icon}:{emo}}}" if icon.isdigit() else html.escape(emo)
    return out


def _btn_cfg_override(btn, cfg, prefix, repl=None):
    """Apply <prefix>_text / _icon / _emoji from a key=value config to one button. Nothing set = the button is returned untouched."""
    t = (cfg.get(f"{prefix}_text") or "").strip()
    ic = (cfg.get(f"{prefix}_icon") or "").strip()
    em = (cfg.get(f"{prefix}_emoji") or "").strip()
    if not (t or ic or em):
        return btn
    for k_, v_ in (repl or {}).items():
        t = t.replace(k_, str(v_))
    ok = _prem_icons_ok()
    cur = btn.get("text", "")
    lead = _LEAD_EMOJI_RE.match(cur)
    lead_str = lead.group(0).strip() if lead else ""
    if ok:
        if t:
            btn["text"] = t
        if ic.isdigit():
            btn["icon_custom_emoji_id"] = ic
            btn["_ic"] = 1
    else:
        base = t or _strip_leading_emoji(cur)
        prefix_emoji = em or lead_str
        btn["text"] = f"{prefix_emoji} {base}".strip() if (t or em) else cur
    return btn


MENU_DESIGN_PRESETS = {      # key -> {preset_id: (label, text)}
    "number_header": {
        "country": ("Country / Waiting style", "🌐 {country_label} {flag} {country_upper}{iso_part}\n{e:5386367538735104399|⏳} {waiting_text}"),
    },
}


def layout_rows_to_text(rows):
    """Parsed layout rows back to the layout text (keeps #ID icons)."""
    lines = []
    for row in rows:
        parts = []
        for kind, label, url in row:
            icon = getattr(label, "icon", None)
            ic = f"#{icon}" if icon else ""
            lab = str(label)
            if kind in ("url", "cmd"):
                parts.append(f"{lab}{ic} :: {url}")
            else:
                parts.append(f"[{kind}{ic}" + (f":{lab}" if lab else "") + "]")
        if parts:
            lines.append(" | ".join(parts))
    return "\n".join(lines)


def _special_msg(key):
    """Menu Design entries that are backed by a rich editor: (settings key, presets, validator, config reader)."""
    if key == "otp_group":
        return ("group_format", GROUP_FMT_PRESETS, group_fmt_validate, group_fmt_cfg)
    return ("upload_broadcast", UBC_PRESETS, ubc_validate, ubc_cfg)


def special_msg_view(key):
    """(text, [button views]) of an entry that is backed by a rich editor config."""
    sett, presets, _v, getcfg = _special_msg(key)
    cfg = getcfg()
    base = presets["style2" if key == "otp_group" else "starter"]
    text = cfg["text"] or base["text"]
    layout = cfg["layout"] if cfg["text"] else base["layout"]
    views = []
    if str(layout).strip():
        rows, err = group_fmt_parse_layout(layout)
        for row in (rows or []):
            for kind, label, url in row:
                if kind in ("url", "cmd"):
                    views.append({"text": str(label), "target": url})
                else:
                    views.append({"text": str(label) or kind, "target": f"[{kind}]"})
    return text, views, cfg["mode"]


def special_msg_save(key, text=None, layout=None, mode=None):
    """-> error text or None. Saving switches the editor to Custom (the original look stays available via Use Default)."""
    sett, presets, validate, getcfg = _special_msg(key)
    cfg = getcfg()
    base = presets["style2" if key == "otp_group" else "starter"]
    new_text = cfg["text"] or base["text"] if text is None else text
    new_layout = (cfg["layout"] if cfg["text"] else base["layout"]) if layout is None else layout
    err = validate(new_text, new_layout)
    if err:
        return err
    bot_settings[sett] = {"mode": mode or "custom", "text": new_text, "layout": new_layout}
    return None


def special_msg_add_button(key, text, url, action):
    t, _v, _m = special_msg_view(key)
    sett, presets, validate, getcfg = _special_msg(key)
    cfg = getcfg()
    layout = cfg["layout"] if cfg["text"] else presets["style2" if key == "otp_group" else "starter"]["layout"]
    text, url, action = (text or "").strip(), (url or "").strip(), (action or "").strip()
    if action in _BCX_KINDS:
        line = f"[{action}" + (f":{text}" if text else "") + "]"
    elif url and text:
        line = f"{text} :: {url}"
    else:
        return "Button text আর URL/command দিন — অথবা Bot action বেছে নিন"
    return special_msg_save(key, layout=(layout.rstrip() + "\n" + line).strip())


def special_msg_del_button(key, idx):
    sett, presets, validate, getcfg = _special_msg(key)
    cfg = getcfg()
    layout = cfg["layout"] if cfg["text"] else presets["style2" if key == "otp_group" else "starter"]["layout"]
    rows, err = group_fmt_parse_layout(layout)
    if err or rows is None:
        return "layout পড়া যায়নি"
    flat = [(ri, bi) for ri, r in enumerate(rows) for bi in range(len(r))]
    if not (0 <= idx < len(flat)):
        return "Button list বদলে গেছে — refresh করুন"
    ri, bi = flat[idx]
    del rows[ri][bi]
    rows = [r for r in rows if r]
    new_layout = layout_rows_to_text(rows)
    if key == "otp_group" and not rows:
        return "অন্তত একটা button রাখতে হবে (group post-এ)"
    return special_msg_save(key, layout=new_layout)


def cm_wrap_board(key, board_html, legacy_default=None, repl=None):
    """Menu Design text with a {board} placeholder: the live board stays untouched, the admin's text goes around it."""
    tpl = ((bot_settings.get("custom_messages", {}) or {}).get(key) or {}).get("text")
    if not tpl or tpl.strip() == "{board}" or (legacy_default is not None and tpl == legacy_default):
        return board_html
    for k_, v_ in (repl or {}).items():
        tpl = tpl.replace(k_, str(v_))
    if "{board}" not in tpl:
        return render_body_text(tpl)
    head, _, tail = tpl.partition("{board}")
    return (render_body_text(head) if head.strip() else head) + board_html + (render_body_text(tail) if tail.strip() else tail)


def cm_custom_buttons(key):
    """Menu Design inline buttons of a menu, one per row (style defaults to primary)."""
    out = []
    for b in (((bot_settings.get("custom_messages", {}) or {}).get(key) or {}).get("buttons", [])):
        b_copy = b.copy()
        if "style" not in b_copy:
            b_copy["style"] = "primary"
        out.append([b_copy])
    return out


def _cm_board(key):
    def deco(fn):
        def inner(*a, **k):
            return cm_wrap_board(key, fn(*a, **k))
        inner.__name__ = fn.__name__
        return inner
    return deco

FIXED_SUPPORT_LINK = "https://t.me/abcdnop"      # SUPPORT > Contact Support এই লিংকে যাবে
FIXED_VPN_LINK = "https://t.me/abcdnop"          # GET VPN PROXY এই লিংকে যাবে
DEFAULT_VPN_PROXY_LINK = FIXED_VPN_LINK


def parse_emoji_txt(content, mode, diagnostics=None):
    """📄 Flags/Apps .txt (Premium/Normal upload, ডিফল্ট companion ফাইল — সবাই একই format) parse করে dict বানায়। Upload handler আর startup
    loader দুটোই এই একটামাত্র ফাংশন ব্যবহার করে, তাই format একবারই সংজ্ঞায়িত থাকে। `diagnostics` (dict) দিলে সেখানে 'failed' (parse করা যায়নি এমন লাইন)
    আর 'shared_skipped' (একই calling code একাধিক দেশে থাকায় বাদ পড়া লাইনের সংখ্যা) ভরে দেওয়া হয় — রিপোর্ট মেসেজ দেখানোর জন্য।"""
    result, seen_codes = {}, set()
    def _fail(raw_line):
        if diagnostics is not None:
            diagnostics.setdefault("failed", []).append(raw_line)
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        json_match = re.search(r'(\{.*\})', line)
        if not json_match:
            _fail(raw_line)
            continue
        try:
            data = json.loads(json_match.group(1))
            char, eid = data.get("emoji"), str(data.get("id") or "").strip()
            if not eid.isdigit(): eid = ""   # 🛟 খালি/ভুল id — সাধারণ emoji হিসেবে চলবে, বাটনে কখনো পাঠানো হবে না
            prefix_str = line[:json_match.start()].strip()
            if mode == "flags":
                code_match = re.search(r'\((\d+)\)', prefix_str)
                iso_match = re.search(r'\(([A-Za-z]+)\)', prefix_str)
                if not (code_match and iso_match):
                    tokens = prefix_str.split()
                    code_tok = next((t for t in tokens if t.strip("()").isdigit()), None)
                    iso_tok = next((t for t in tokens if re.fullmatch(r'\(?[A-Za-z]{2,4}\)?', t)), None)
                    code_match = re.match(r'(\d+)', code_tok.strip("()")) if code_tok else None
                    iso_match = re.match(r'([A-Za-z]+)', iso_tok.strip("()")) if iso_tok else None
                if code_match and iso_match and char:
                    code, iso = code_match.group(1), iso_match.group(1).upper()
                    if code in seen_codes:
                        if diagnostics is not None:
                            diagnostics["shared_skipped"] = diagnostics.get("shared_skipped", 0) + 1
                        continue
                    seen_codes.add(code)
                    name = prefix_str
                    for token in [f"({code})", f"({iso_match.group(1)})", code, iso_match.group(1), char]:
                        name = name.replace(token, "")
                    name = name.strip(" ()-|").strip()
                    result[code] = {"char": char, "iso": iso, "name": name or iso, "id": eid}
                else:
                    _fail(raw_line)
            else:
                name = prefix_str.replace(char, "").strip() if char else prefix_str
                if char and name:
                    result[name.upper()] = {"char": char, "id": eid, "name": name}
                else:
                    _fail(raw_line)
        except Exception:
            _fail(raw_line)
    return result


bot_settings = {
    "admins": [OWNER_ID],
    "panels": [], 
    "fw_groups": [{"chat_id": "-1005850846917", "buttons": []}], 
    "otp_link": "https://t.me/rajotpg",
    "channel_link": "https://t.me/raj7hd",
    "withdraw_on": True,
    "min_withdraw": 30.0,
    "otp_reward": 0.1,
    "refer_reward": 0.2,
    "currency": "USDT",
    "service_country_rewards": {},
    "ui_color_mode": "on",
    "custom_button_colors": {},
    "custom_button_icons": {},
    "menu_buttons": {},
    "cooldown": 10,
    "recycle_numbers": False,    # False = when a user has used up every unused number, say "out of stock" (True = old behaviour: reset used numbers and hand them out again)
    "traffic_style2": False,     # Live Traffic: False = default board, True = Style 2 (service | country | percent)
    "traffic_minutes": 5,        # Live Traffic window in minutes (1-60)
    "traffic_rows": 5,           # Style 2: how many rows to show
    "number_owner_ttl": 30,      # minutes a number stays owned by the user who took it (OTP goes only to the current owner)
    "num_req": 3,
    "num_share": 1, 
    "num_req_nexa": 0,   # 🌟 0 = global num_req ব্যবহার হবে; >0 হলে শুধু Nexa-র জন্য আলাদা সংখ্যা
    "num_req_voltx": 0,  # 🌟 একইভাবে VoltX-এর জন্য
    "num_req_yehub": 0,  # 🌟 একইভাবে YEHUB-এর জন্য
    "num_req_multi": 0,  # Multi Panels: 0 = use global num_req
    "support_link": "https://t.me/abcdnop",
    "vpn_proxy_link": "https://t.me/abcdnop",   # 🛡 GET VPN PROXY বাটনের link (Staff Console > Withdraw & System থেকে বদলানো যায়)
    "w_methods": ["bKash", "Nagad", "Rocket", "Binance"],
    "w_group": "", 
    
    "fj_on": False,
    "fj_channels": [], 
    "nexa_keys": [], 
    "search_countries": [],
    "nexa_services": {},
    "voltx_services": {},
    "inbox_format": {"mode": "default"},  # OTP receive (owner inbox): default = original, custom = admin template
    "custom_body_emojis": {},  # admin overrides of the text-emoji map: {normal emoji: premium id ('' = keep plain)}
    "upload_broadcast": {"mode": "default"},  # after-upload broadcast: default = original, custom = admin template, off = none
    "group_format": {"mode": "default"},  # OTP group post format: default = original, custom = admin template
    "multi_services": {},  # Multi Panel ranges: {panel_id: {service: {country: [ranges]}}}
    "yehub_services": {},  # 🌟 YEHUB/YESMS: {service: {country: {"range_id": "...", "enabled": True}}}
    "premium_flags": {
        "1": {"char": "🇺🇸", "iso": "US", "name": "USA/Canada"},
        "7": {"char": "🇷🇺", "iso": "RU", "name": "Russia/Kazakhstan"},
        "20": {"char": "🇪🇬", "iso": "EG", "name": "Egypt"},
        "27": {"char": "🇿🇦", "iso": "ZA", "name": "South Africa"},
        "30": {"char": "🇬🇷", "iso": "GR", "name": "Greece"},
        "31": {"char": "🇳🇱", "iso": "NL", "name": "Netherlands"},
        "32": {"char": "🇧🇪", "iso": "BE", "name": "Belgium"},
        "33": {"char": "🇫🇷", "iso": "FR", "name": "France"},
        "34": {"char": "🇪🇸", "iso": "ES", "name": "Spain"},
        "36": {"char": "🇭🇺", "iso": "HU", "name": "Hungary"},
        "39": {"char": "🇮🇹", "iso": "IT", "name": "Italy"},
        "40": {"char": "🇷🇴", "iso": "RO", "name": "Romania"},
        "41": {"char": "🇨🇭", "iso": "CH", "name": "Switzerland"},
        "43": {"char": "🇦🇹", "iso": "AT", "name": "Austria"},
        "44": {"char": "🇬🇧", "iso": "GB", "name": "United Kingdom"},
        "45": {"char": "🇩🇰", "iso": "DK", "name": "Denmark"},
        "46": {"char": "🇸🇪", "iso": "SE", "name": "Sweden"},
        "47": {"char": "🇳🇴", "iso": "NO", "name": "Norway"},
        "48": {"char": "🇵🇱", "iso": "PL", "name": "Poland"},
        "49": {"char": "🇩🇪", "iso": "DE", "name": "Germany"},
        "51": {"char": "🇵🇪", "iso": "PE", "name": "Peru"},
        "52": {"char": "🇲🇽", "iso": "MX", "name": "Mexico"},
        "53": {"char": "🇨🇺", "iso": "CU", "name": "Cuba"},
        "54": {"char": "🇦🇷", "iso": "AR", "name": "Argentina"},
        "55": {"char": "🇧🇷", "iso": "BR", "name": "Brazil"},
        "56": {"char": "🇨🇱", "iso": "CL", "name": "Chile"},
        "57": {"char": "🇨🇴", "iso": "CO", "name": "Colombia"},
        "58": {"char": "🇻🇪", "iso": "VE", "name": "Venezuela"},
        "60": {"char": "🇲🇾", "iso": "MY", "name": "Malaysia"},
        "61": {"char": "🇦🇺", "iso": "AU", "name": "Australia"},
        "62": {"char": "🇮🇩", "iso": "ID", "name": "Indonesia"},
        "63": {"char": "🇵🇭", "iso": "PH", "name": "Philippines"},
        "64": {"char": "🇳🇿", "iso": "NZ", "name": "New Zealand"},
        "65": {"char": "🇸🇬", "iso": "SG", "name": "Singapore"},
        "66": {"char": "🇹🇭", "iso": "TH", "name": "Thailand"},
        "81": {"char": "🇯🇵", "iso": "JP", "name": "Japan"},
        "82": {"char": "🇰🇷", "iso": "KR", "name": "South Korea"},
        "84": {"char": "🇻🇳", "iso": "VN", "name": "Vietnam"},
        "86": {"char": "🇨🇳", "iso": "CN", "name": "China"},
        "90": {"char": "🇹🇷", "iso": "TR", "name": "Turkey"},
        "91": {"char": "🇮🇳", "iso": "IN", "name": "India"},
        "92": {"char": "🇵🇰", "iso": "PK", "name": "Pakistan"},
        "93": {"char": "🇦🇫", "iso": "AF", "name": "Afghanistan"},
        "94": {"char": "🇱🇰", "iso": "LK", "name": "Sri Lanka"},
        "95": {"char": "🇲🇲", "iso": "MM", "name": "Myanmar"},
        "98": {"char": "🇮🇷", "iso": "IR", "name": "Iran"},
        "211": {"char": "🇸🇸", "iso": "SS", "name": "South Sudan"},
        "212": {"char": "🇲🇦", "iso": "MA", "name": "Morocco"},
        "213": {"char": "🇩🇿", "iso": "DZ", "name": "Algeria"},
        "216": {"char": "🇹🇳", "iso": "TN", "name": "Tunisia"},
        "218": {"char": "🇱🇾", "iso": "LY", "name": "Libya"},
        "220": {"char": "🇬🇲", "iso": "GM", "name": "Gambia"},
        "221": {"char": "🇸🇳", "iso": "SN", "name": "Senegal"},
        "222": {"char": "🇲🇷", "iso": "MR", "name": "Mauritania"},
        "223": {"char": "🇲🇱", "iso": "ML", "name": "Mali"},
        "224": {"char": "🇬🇳", "iso": "GN", "name": "Guinea"},
        "225": {"char": "🇨🇮", "iso": "CI", "name": "Ivory Coast"},
        "226": {"char": "🇧🇫", "iso": "BF", "name": "Burkina Faso"},
        "227": {"char": "🇳🇪", "iso": "NE", "name": "Niger"},
        "228": {"char": "🇹🇬", "iso": "TG", "name": "Togo"},
        "229": {"char": "🇧🇯", "iso": "BJ", "name": "Benin"},
        "230": {"char": "🇲🇺", "iso": "MU", "name": "Mauritius"},
        "231": {"char": "🇱🇷", "iso": "LR", "name": "Liberia"},
        "232": {"char": "🇸🇱", "iso": "SL", "name": "Sierra Leone"},
        "233": {"char": "🇬🇭", "iso": "GH", "name": "Ghana"},
        "234": {"char": "🇳🇬", "iso": "NG", "name": "Nigeria"},
        "235": {"char": "🇹🇩", "iso": "TD", "name": "Chad"},
        "236": {"char": "🇨🇫", "iso": "CF", "name": "Central African Republic"},
        "237": {"char": "🇨🇲", "iso": "CM", "name": "Cameroon"},
        "238": {"char": "🇨🇻", "iso": "CV", "name": "Cape Verde"},
        "239": {"char": "🇸🇹", "iso": "ST", "name": "Sao Tome and Principe"},
        "240": {"char": "🇬🇶", "iso": "GQ", "name": "Equatorial Guinea"},
        "241": {"char": "🇬🇦", "iso": "GA", "name": "Gabon"},
        "242": {"char": "🇨🇬", "iso": "CG", "name": "Congo"},
        "243": {"char": "🇨🇩", "iso": "CD", "name": "DR Congo"},
        "244": {"char": "🇦🇴", "iso": "AO", "name": "Angola"},
        "245": {"char": "🇬🇼", "iso": "GW", "name": "Guinea-Bissau"},
        "246": {"char": "🇮🇴", "iso": "IO", "name": "Diego Garcia"},
        "248": {"char": "🇸🇨", "iso": "SC", "name": "Seychelles"},
        "249": {"char": "🇸🇩", "iso": "SD", "name": "Sudan"},
        "250": {"char": "🇷🇼", "iso": "RW", "name": "Rwanda"},
        "251": {"char": "🇪🇹", "iso": "ET", "name": "Ethiopia"},
        "252": {"char": "🇸🇴", "iso": "SO", "name": "Somalia"},
        "253": {"char": "🇩🇯", "iso": "DJ", "name": "Djibouti"},
        "254": {"char": "🇰🇪", "iso": "KE", "name": "Kenya"},
        "255": {"char": "🇹🇿", "iso": "TZ", "name": "Tanzania"},
        "256": {"char": "🇺🇬", "iso": "UG", "name": "Uganda"},
        "257": {"char": "🇧🇮", "iso": "BI", "name": "Burundi"},
        "258": {"char": "🇲🇿", "iso": "MZ", "name": "Mozambique"},
        "260": {"char": "🇿🇲", "iso": "ZM", "name": "Zambia"},
        "261": {"char": "🇲🇬", "iso": "MG", "name": "Madagascar"},
        "262": {"char": "🇷🇪", "iso": "RE", "name": "Reunion/Mayotte"},
        "263": {"char": "🇿🇼", "iso": "ZW", "name": "Zimbabwe"},
        "264": {"char": "🇳🇦", "iso": "NA", "name": "Namibia"},
        "265": {"char": "🇲🇼", "iso": "MW", "name": "Malawi"},
        "266": {"char": "🇱🇸", "iso": "LS", "name": "Lesotho"},
        "267": {"char": "🇧🇼", "iso": "BW", "name": "Botswana"},
        "268": {"char": "🇸🇿", "iso": "SZ", "name": "Eswatini"},
        "269": {"char": "🇰🇲", "iso": "KM", "name": "Comoros"},
        "290": {"char": "🇸🇭", "iso": "SH", "name": "Saint Helena"},
        "291": {"char": "🇪🇷", "iso": "ER", "name": "Eritrea"},
        "297": {"char": "🇦🇼", "iso": "AW", "name": "Aruba"},
        "298": {"char": "🇫🇴", "iso": "FO", "name": "Faroe Islands"},
        "299": {"char": "🇬🇱", "iso": "GL", "name": "Greenland"},
        "350": {"char": "🇬🇮", "iso": "GI", "name": "Gibraltar"},
        "351": {"char": "🇵🇹", "iso": "PT", "name": "Portugal"},
        "352": {"char": "🇱🇺", "iso": "LU", "name": "Luxembourg"},
        "353": {"char": "🇮🇪", "iso": "IE", "name": "Ireland"},
        "354": {"char": "🇮🇸", "iso": "IS", "name": "Iceland"},
        "355": {"char": "🇦🇱", "iso": "AL", "name": "Albania"},
        "356": {"char": "🇲🇹", "iso": "MT", "name": "Malta"},
        "357": {"char": "🇨🇾", "iso": "CY", "name": "Cyprus"},
        "358": {"char": "🇫🇮", "iso": "FI", "name": "Finland"},
        "359": {"char": "🇧🇬", "iso": "BG", "name": "Bulgaria"},
        "370": {"char": "🇱🇹", "iso": "LT", "name": "Lithuania"},
        "371": {"char": "🇱🇻", "iso": "LV", "name": "Latvia"},
        "372": {"char": "🇪🇪", "iso": "EE", "name": "Estonia"},
        "373": {"char": "🇲🇩", "iso": "MD", "name": "Moldova"},
        "374": {"char": "🇦🇲", "iso": "AM", "name": "Armenia"},
        "375": {"char": "🇧🇾", "iso": "BY", "name": "Belarus"},
        "376": {"char": "🇦🇩", "iso": "AD", "name": "Andorra"},
        "377": {"char": "🇲🇨", "iso": "MC", "name": "Monaco"},
        "378": {"char": "🇸🇲", "iso": "SM", "name": "San Marino"},
        "380": {"char": "🇺🇦", "iso": "UA", "name": "Ukraine"},
        "381": {"char": "🇷🇸", "iso": "RS", "name": "Serbia"},
        "382": {"char": "🇲🇪", "iso": "ME", "name": "Montenegro"},
        "383": {"char": "🇽🇰", "iso": "XK", "name": "Kosovo"},
        "385": {"char": "🇭🇷", "iso": "HR", "name": "Croatia"},
        "386": {"char": "🇸🇮", "iso": "SI", "name": "Slovenia"},
        "387": {"char": "🇧🇦", "iso": "BA", "name": "Bosnia and Herzegovina"},
        "389": {"char": "🇲🇰", "iso": "MK", "name": "North Macedonia"},
        "420": {"char": "🇨🇿", "iso": "CZ", "name": "Czech Republic"},
        "421": {"char": "🇸🇰", "iso": "SK", "name": "Slovakia"},
        "423": {"char": "🇱🇮", "iso": "LI", "name": "Liechtenstein"},
        "500": {"char": "🇫🇰", "iso": "FK", "name": "Falkland Islands"},
        "501": {"char": "🇧🇿", "iso": "BZ", "name": "Belize"},
        "502": {"char": "🇬🇹", "iso": "GT", "name": "Guatemala"},
        "503": {"char": "🇸🇻", "iso": "SV", "name": "El Salvador"},
        "504": {"char": "🇭🇳", "iso": "HN", "name": "Honduras"},
        "505": {"char": "🇳🇮", "iso": "NI", "name": "Nicaragua"},
        "506": {"char": "🇨🇷", "iso": "CR", "name": "Costa Rica"},
        "507": {"char": "🇵🇦", "iso": "PA", "name": "Panama"},
        "508": {"char": "🇵🇲", "iso": "PM", "name": "Saint Pierre and Miquelon"},
        "509": {"char": "🇭🇹", "iso": "HT", "name": "Haiti"},
        "590": {"char": "🇬🇵", "iso": "GP", "name": "Guadeloupe"},
        "591": {"char": "🇧🇴", "iso": "BO", "name": "Bolivia"},
        "592": {"char": "🇬🇾", "iso": "GY", "name": "Guyana"},
        "593": {"char": "🇪🇨", "iso": "EC", "name": "Ecuador"},
        "594": {"char": "🇬🇫", "iso": "GF", "name": "French Guiana"},
        "595": {"char": "🇵🇾", "iso": "PY", "name": "Paraguay"},
        "596": {"char": "🇲🇶", "iso": "MQ", "name": "Martinique"},
        "597": {"char": "🇸🇷", "iso": "SR", "name": "Suriname"},
        "598": {"char": "🇺🇾", "iso": "UY", "name": "Uruguay"},
        "599": {"char": "🇨🇼", "iso": "CW", "name": "Curacao"},
        "670": {"char": "🇹🇱", "iso": "TL", "name": "Timor-Leste"},
        "672": {"char": "🇳🇫", "iso": "NF", "name": "Norfolk Island"},
        "673": {"char": "🇧🇳", "iso": "BN", "name": "Brunei"},
        "674": {"char": "🇳🇷", "iso": "NR", "name": "Nauru"},
        "675": {"char": "🇵🇬", "iso": "PG", "name": "Papua New Guinea"},
        "676": {"char": "🇹🇴", "iso": "TO", "name": "Tonga"},
        "677": {"char": "🇸🇧", "iso": "SB", "name": "Solomon Islands"},
        "678": {"char": "🇻🇺", "iso": "VU", "name": "Vanuatu"},
        "679": {"char": "🇫🇯", "iso": "FJ", "name": "Fiji"},
        "680": {"char": "🇵🇼", "iso": "PW", "name": "Palau"},
        "681": {"char": "🇼🇫", "iso": "WF", "name": "Wallis and Futuna"},
        "682": {"char": "🇨🇰", "iso": "CK", "name": "Cook Islands"},
        "683": {"char": "🇳🇺", "iso": "NU", "name": "Niue"},
        "685": {"char": "🇼🇸", "iso": "WS", "name": "Samoa"},
        "686": {"char": "🇰🇮", "iso": "KI", "name": "Kiribati"},
        "687": {"char": "🇳🇨", "iso": "NC", "name": "New Caledonia"},
        "688": {"char": "🇹🇻", "iso": "TV", "name": "Tuvalu"},
        "689": {"char": "🇵🇫", "iso": "PF", "name": "French Polynesia"},
        "690": {"char": "🇹🇰", "iso": "TK", "name": "Tokelau"},
        "691": {"char": "🇫🇲", "iso": "FM", "name": "Micronesia"},
        "692": {"char": "🇲🇭", "iso": "MH", "name": "Marshall Islands"},
        "850": {"char": "🇰🇵", "iso": "KP", "name": "North Korea"},
        "852": {"char": "🇭🇰", "iso": "HK", "name": "Hong Kong"},
        "853": {"char": "🇲🇴", "iso": "MO", "name": "Macau"},
        "855": {"char": "🇰🇭", "iso": "KH", "name": "Cambodia"},
        "856": {"char": "🇱🇦", "iso": "LA", "name": "Laos"},
        "880": {"char": "🇧🇩", "iso": "BD", "name": "Bangladesh"},
        "886": {"char": "🇹🇼", "iso": "TW", "name": "Taiwan"},
        "960": {"char": "🇲🇻", "iso": "MV", "name": "Maldives"},
        "961": {"char": "🇱🇧", "iso": "LB", "name": "Lebanon"},
        "962": {"char": "🇯🇴", "iso": "JO", "name": "Jordan"},
        "963": {"char": "🇸🇾", "iso": "SY", "name": "Syria"},
        "964": {"char": "🇮🇶", "iso": "IQ", "name": "Iraq"},
        "965": {"char": "🇰🇼", "iso": "KW", "name": "Kuwait"},
        "966": {"char": "🇸🇦", "iso": "SA", "name": "Saudi Arabia"},
        "967": {"char": "🇾🇪", "iso": "YE", "name": "Yemen"},
        "968": {"char": "🇴🇲", "iso": "OM", "name": "Oman"},
        "970": {"char": "🇵🇸", "iso": "PS", "name": "Palestine"},
        "971": {"char": "🇦🇪", "iso": "AE", "name": "UAE"},
        "972": {"char": "🇮🇱", "iso": "IL", "name": "Israel"},
        "973": {"char": "🇧🇭", "iso": "BH", "name": "Bahrain"},
        "974": {"char": "🇶🇦", "iso": "QA", "name": "Qatar"},
        "975": {"char": "🇧🇹", "iso": "BT", "name": "Bhutan"},
        "976": {"char": "🇲🇳", "iso": "MN", "name": "Mongolia"},
        "977": {"char": "🇳🇵", "iso": "NP", "name": "Nepal"},
        "992": {"char": "🇹🇯", "iso": "TJ", "name": "Tajikistan"},
        "993": {"char": "🇹🇲", "iso": "TM", "name": "Turkmenistan"},
        "994": {"char": "🇦🇿", "iso": "AZ", "name": "Azerbaijan"},
        "995": {"char": "🇬🇪", "iso": "GE", "name": "Georgia"},
        "996": {"char": "🇰🇬", "iso": "KG", "name": "Kyrgyzstan"},
        "998": {"char": "🇺🇿", "iso": "UZ", "name": "Uzbekistan"}
    },
        "premium_apps": {
        "FACEBOOK": {"char": "📘", "id": "", "name": "Facebook"},
        "WHATSAPP": {"char": "💬", "id": "", "name": "WhatsApp"},
        "INSTAGRAM": {"char": "📸", "id": "", "name": "Instagram"},
        "TIKTOK": {"char": "🎵", "id": "", "name": "TikTok"},
    },
    "custom_messages": copy.deepcopy(DEFAULT_CUSTOM_MESSAGES)
}

# 🌟 Premium Emoji বন্ধ/মুছে ফেললে যে সাধারণ (plain) তালিকায় ফিরে যাবে তার ব্যাকআপ
DEFAULT_PREMIUM_FLAGS = copy.deepcopy(bot_settings["premium_flags"])
DEFAULT_PREMIUM_APPS = copy.deepcopy(bot_settings["premium_apps"])

# 🌟 Premium ↔ Normal (Default) — দুটো সেটই এখন আলাদাভাবে upload/download/switch করা যায়।
# bot_settings["premium_flags"/"premium_apps"] সবসময় *সক্রিয়* সেট (বাকি সব কোড এখান থেকেই পড়ে) —
# এই ব্যাকআপ dict গুলো Premium আর Normal সেটকে আলাদা রাখে যাতে সুইচ করলে কোনো ডেটা হারায় না।
bot_settings.setdefault("emoji_flags_premium", {})
bot_settings.setdefault("emoji_apps_premium", {})
bot_settings.setdefault("emoji_flags_normal", copy.deepcopy(DEFAULT_PREMIUM_FLAGS))
bot_settings.setdefault("emoji_apps_normal", copy.deepcopy(DEFAULT_PREMIUM_APPS))
bot_settings.setdefault("emoji_active_set", "normal")


number_batches = {}
used_numbers_list = []
nexa_assigned_numbers = {} 
voltx_assigned_numbers = {}  # 🌟 VoltX number tracking
number_source_map = {}  # 🎯 কোন নাম্বার কোন Service+Country লিস্ট থেকে নেওয়া হয়েছে — OTP এলে ঠিক ওই লিস্টের reward দেওয়ার জন্য
NEXA_BASE_URL = "http://63.141.255.227"
total_uploaded_stats = 0
total_assigned_stats = 0
processed_otps = set()
processed_otps_order = deque()  # FIFO eviction — prevents duplicate OTP delivery after clear
recent_traffic = []
TRAFFIC_WINDOW_SECONDS = 5 * 3600     # Live Traffic সবসময় গত ৫ ঘণ্টা দেখায়
TRAFFIC_KEEP_SECONDS = 5 * 3600 + 300 # মেমোরিতে ৫ ঘণ্টা + একটু বাড়তি রাখা হয়
user_banned_cache = {}
otp_received_numbers = set()
OTP_RECEIVED_CAP = 5000  # 🌟 Memory cap — prevents unbounded growth on long-running hosts
otp_received_order = deque()  # tracks insertion order so we can evict the oldest entries

def _track_processed_otp(uid):
    """Add a unique_id to processed_otps with FIFO eviction (no dangerous clear())."""
    global processed_otps, processed_otps_order
    processed_otps.add(uid)
    processed_otps_order.append(uid)
    while len(processed_otps_order) > 5000:
        oldest = processed_otps_order.popleft()
        processed_otps.discard(oldest)

def _track_otp_received(num):
    """Add a number to otp_received_numbers with a hard memory cap (FIFO eviction)."""
    global otp_received_numbers, otp_received_order
    if not num or num in otp_received_numbers:
        return
    otp_received_numbers.add(num)
    otp_received_order.append(num)
    while len(otp_received_order) > OTP_RECEIVED_CAP:
        oldest = otp_received_order.popleft()
        otp_received_numbers.discard(oldest)

panel_warmup_done = False
nexa_warmup_done = False

RECENT_TRAFFIC_CAP = 10000  # 🌟 Live Traffic UI শুধু 'Last 5 minutes' দেখায়, তাই এর বেশি পুরনো এন্ট্রি রাখার দরকার নেই

def storage_cleanup_stats():
    """🧹 Storage Cleanup চালানোর আগে বর্তমান অবস্থা হিসাব করে — কী কী পরিষ্কার হতে পারে তার প্রিভিউ। local_users_db (balance/total_otps/refer stats) কখনোই ছোঁয়া হয় না।"""
    empty_batches = sum(1 for b in number_batches.values() if not b.get("numbers"))
    all_live_numbers = set()
    for b in number_batches.values():
        for n_obj in b.get("numbers", []):
            all_live_numbers.add(n_obj["num"])
    orphaned_used = sum(1 for n in used_numbers_list if n not in all_live_numbers)
    traffic_excess = max(0, len(recent_traffic) - RECENT_TRAFFIC_CAP)
    return {
        "empty_batches": empty_batches,
        "total_batches": len(number_batches),
        "orphaned_used_numbers": orphaned_used,
        "total_used_numbers": len(used_numbers_list),
        "traffic_excess": traffic_excess,
        "total_traffic": len(recent_traffic),
        "total_users": len(local_users_db),
    }

def run_storage_cleanup():
    """🧹 নিরাপদে অপ্রয়োজনীয়/পুরনো ডেটা পরিষ্কার করে (খালি number batch, আর কোনো batch এ নেই এমন used number, পুরনো traffic log)।
    ⚠️ local_users_db (ইউজারের balance, total_otps, refer_income, refer count) আর local_withdrawals_db (withdrawal history) — এই দুটোতে কখনোই হাত দেয় না।
    """
    global number_batches, used_numbers_list, recent_traffic
    stats_before = storage_cleanup_stats()

    # 1. খালি (numbers: []) batch মুছে ফেলা — এগুলো আর কোনো কাজে লাগে না
    number_batches = {bid: b for bid, b in number_batches.items() if b.get("numbers")}

    # 2. যেসব used number আর কোনো batch এ নেই (তাদের batch খালি হয়ে মুছে গেছে), সেগুলো used_numbers_list থেকেও মুছে ফেলা — নিরাপদ, কারণ ওই নম্বর আর কোথাও reference হচ্ছে না
    all_live_numbers = set()
    for b in number_batches.values():
        for n_obj in b.get("numbers", []):
            all_live_numbers.add(n_obj["num"])
    used_numbers_list = [n for n in used_numbers_list if n in all_live_numbers]

    # 3. recent_traffic শুধু সাম্প্রতিক entry রাখা (Live Traffic UI এর জন্য পুরনো দরকার নেই)
    if len(recent_traffic) > RECENT_TRAFFIC_CAP:
        recent_traffic = recent_traffic[-RECENT_TRAFFIC_CAP:]

    save_db()
    return stats_before

# Active HTTP sessions for Auto Captcha Panels
panel_sessions = {}

# 🌟 sAjaxSource (AJAX/DataTable) and Fallback HTML Parser Helper Function
_CPT_DEBUG = {}


def _cpt_cell(v):
    """A table cell (may contain HTML) -> plain text."""
    t = re.sub(r"<[^>]+>", " ", str(v if v is not None else ""))
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def _cpt_note(p, mode, rows, n_idx, m_idx, extra=""):
    try:
        sample = rows[0] if rows else []
        _CPT_DEBUG[p.get("name", "?")] = {
            "mode": mode, "rows": len(rows), "n_idx": n_idx + 1, "m_idx": m_idx + 1, "extra": extra,
            "sample": [str(_cpt_cell(c))[:50] for c in list(sample)[:12]]}
    except Exception:
        pass


def cpt_debug_text(p):
    d = _CPT_DEBUG.get(p.get("name", "?"))
    if not d:
        return "No diagnostic info yet."
    lines = [f"Mode: {d['mode']} | rows found: {d['rows']} | configured columns: number=#{d['n_idx']}, message=#{d['m_idx']}"]
    if d.get("extra"):
        lines.append(d["extra"])
    smp = d.get("sample") or []
    if d["rows"] <= 3 and smp and all(re.fullmatch(r"[\d.,\s:%-]*", str(c)) and len(re.sub(r"\D", "", str(c))) < 8 for c in smp):
        lines.append("⚠️ This row is only small numbers / zeros = a TOTALS row of a STATISTICS page (or there is no SMS in the selected date range). "
                     "The bot is reading the wrong page. Open the panel in your browser, go to the page that lists EVERY SMS (columns like date, range, number, sender, message), "
                     "copy that page's URL and paste it in 'Messages page URL' (msg_link). Make sure it shows today's SMS.")
    if d.get("sample"):
        lines.append("First row (column #1, #2, #3 ...): " + " | ".join(f"#{i + 1}={v!r}" for i, v in enumerate(d["sample"])))
    if d.get("auto"):
        lines.append(d["auto"])
    if d["rows"] == 0:
        lines.append("The page has NO rows -> wrong Msg Link, the panel really has no SMS right now, or the table is loaded some other way.")
    elif not d.get("auto_ok"):
        lines.append("Rows exist but no number/OTP could be read -> set 'Number column #' and 'Message column #' to the column numbers shown above.")
    return "\n".join(lines)


def _cpt_rescue(p, rows):
    """The configured column numbers found nothing -> detect the number column and the message column from the data itself."""
    table = [[_cpt_cell(c) for c in r] for r in rows if isinstance(r, (list, tuple)) and len(r) >= 2]
    if not table:
        return []
    ncols = max(len(r) for r in table)
    best_n = (0, None)
    best_m = (0, None)
    for c in range(ncols):
        vals = [r[c] if c < len(r) else "" for r in table]
        ns = sum(1 for v in vals if re.fullmatch(r"[+\d][\d\s\-()+]{6,20}", v or "x") and 8 <= len(re.sub(r"\D", "", v)) <= 15)
        ms = sum(1 for v in vals if len(v) >= 8 and re.search(r"[A-Za-z\u0980-\u09FF\u0600-\u06FF]", v) and extract_otp_code(v))
        if ns > best_n[0]:
            best_n = (ns, c)
        if ms > best_m[0]:
            best_m = (ms, c)
    d = _CPT_DEBUG.setdefault(p.get("name", "?"), {})
    if best_n[1] is None or best_m[1] is None or best_n[1] == best_m[1]:
        return []
    out = []
    for r in table:
        if len(r) <= max(best_n[1], best_m[1]):
            continue
        num = re.sub(r"\D", "", r[best_n[1]])
        msg = r[best_m[1]]
        if 5 <= len(num) <= 18:
            otp = extract_otp_code(msg)
            if otp and len(msg) > 4:
                out.append({"number": num, "message": msg, "otp": otp})
    if out:
        d["auto_ok"] = True
        d["auto"] = (f"✅ Auto-detected columns: number=#{best_n[1] + 1}, message=#{best_m[1] + 1} (your configured columns were wrong, "
                     f"so the bot used these). Set them in the panel to make it permanent.")
    return out


def fetch_cpt_panel_cdrs(p, session, check_url):
    res = session.get(check_url, timeout=15)
    html_text = res.text
    
    # Check if session expired or redirected to login page
    if "login" in html_text.lower() or "signin" in html_text.lower() or any(x in html_text for x in ["Sign in to your account", "Please sign in", "Welcome back!"]):
        raise Exception("Session expired")
        
    soup = BeautifulSoup(html_text, 'html.parser')

    # Count columns from HTML table header (to set iColumns correctly)
    detected_col_count = 7
    for table in soup.find_all('table'):
        header_rows = table.find_all('tr')
        if header_rows:
            first_row_cols = header_rows[0].find_all(['th', 'td'])
            if len(first_row_cols) > detected_col_count:
                detected_col_count = len(first_row_cols)
                break

    s_ajax_source = ""
    for script in soup.find_all("script"):
        script_text = script.string or ""
        # Pattern 1: sAjaxSource (legacy DataTables)
        match = re.search(r'sAjaxSource"?\s*:\s*"([^"]+)"', script_text)
        if match:
            s_ajax_source = match.group(1)
            break
        # Pattern 2: ajax: "url" (DataTables 1.10+)
        match = re.search(r'["\']ajax["\']\s*:\s*["\']([^"\']+)["\']', script_text)
        if match:
            s_ajax_source = match.group(1)
            break
        # Pattern 3: ajax: { url: "..." }
        match = re.search(r'["\']?ajax["\']?\s*:\s*\{[^}]*["\']?url["\']?\s*:\s*["\']([^"\']+)["\']', script_text)
        if match:
            s_ajax_source = match.group(1)
            break
        # Pattern 4: url: "..." inside DataTable/dataTable call context
        if 'DataTable' in script_text or 'dataTable' in script_text:
            match = re.search(r'"url"\s*:\s*"([^"]+)"', script_text)
            if match:
                s_ajax_source = match.group(1)
                break
            
    results = []
    
    n_col_name = p.get("num_col_name", "number").lower()
    m_col_name = p.get("msg_col_name", "message").lower()
    n_idx = int(p.get("num_col_idx", 1)) - 1 if p.get("num_col_idx") else 1
    m_idx = int(p.get("msg_col_idx", 2)) - 1 if p.get("msg_col_idx") else 2

    # 5.1 If sAjaxSource AJAX link is found
    if s_ajax_source:
        baseUrl = p.get("login_url", "").split("/client")[0].split("/login")[0].strip()
        if not baseUrl.startswith("http"):
            baseUrl = "http://" + baseUrl
            
        full_ajax_url = ""
        if s_ajax_source.startswith("http"):
            full_ajax_url = s_ajax_source
        elif s_ajax_source.startswith("/"):
            full_ajax_url = f"{baseUrl}{s_ajax_source}"
        else:
            last_slash_idx = check_url.rfind("/")
            if last_slash_idx > 0:
                current_dir = check_url[:last_slash_idx]
            else:
                current_dir = check_url.rstrip("/")
            full_ajax_url = f"{current_dir}/{s_ajax_source}"

        if "iDisplayLength" not in full_ajax_url:
            col_search = "&".join([f"sSearch_{i}=&bRegex_{i}=false&bSearchable_{i}=true&bSortable_{i}=true" for i in range(detected_col_count)])
            query_params = f"sEcho=1&iColumns={detected_col_count}&iDisplayStart=0&iDisplayLength=9999&sSearch=&bRegex=false&iSortingCols=1&iSortCol_0=0&sSortDir_0=desc&{col_search}"
            divider = "&" if "?" in full_ajax_url else "?"
            full_ajax_url += f"{divider}{query_params}"

        ajax_headers = {
            "Referer": check_url,
            "X-Requested-With": "XMLHttpRequest"
        }
        
        ajax_res = session.get(full_ajax_url, headers=ajax_headers, timeout=15)
        # Rate limit detection — wait and retry once
        rate_limit_phrases = ["too many times", "try again", "rate limit", "slow down", "429", "blocked"]
        if not ajax_res.text.strip():
            raise Exception("AJAX URL returned empty response. Check your Msg Link / check_url setting.")
        if any(ph in ajax_res.text.lower() for ph in rate_limit_phrases) and ajax_res.text.strip()[0] != '{':
            time.sleep(6)
            ajax_res = session.get(full_ajax_url, headers=ajax_headers, timeout=15)
        try:
            data_dict = ajax_res.json()
        except Exception:
            raise Exception(f"AJAX response is not valid JSON. Got: {ajax_res.text[:120]!r}")
        rows = data_dict.get("aaData", [])
        for row_val in rows:
            if not isinstance(row_val, list):
                continue
                
            if len(row_val) < max(n_idx, m_idx) + 1:
                continue
                
            num_val = row_val[n_idx] if (0 <= n_idx < len(row_val)) else row_val[2]
            msg_val = row_val[m_idx] if (0 <= m_idx < len(row_val)) else row_val[4]
            
            clean_num = re.sub(r'\D', '', str(num_val))
            if clean_num and 5 <= len(clean_num) <= 18:
                otp = extract_otp_code(msg_val)
                if otp and len(msg_val) > 4:
                    results.append({"number": clean_num, "message": msg_val, "otp": otp})
        _cpt_note(p, "ajax", [r_ for r_ in rows if isinstance(r_, list)], n_idx, m_idx, extra=f"Page read: {check_url}\nData URL: {full_ajax_url.split('?')[0]}")
        if not results:
            results = _cpt_rescue(p, rows)
                    
    else:
        # 5.2 Backup logic to read from direct HTML table
        tables = soup.find_all('table')
        for table in tables:
            rows = table.find_all('tr')
            if not rows: continue
            
            final_n_idx = n_idx
            final_m_idx = m_idx
            
            header_cells = rows[0].find_all(['th', 'td'])
            for i, cell in enumerate(header_cells):
                c_text = cell.get_text(strip=True).lower()
                if n_col_name in c_text: final_n_idx = i
                if m_col_name in c_text: final_m_idx = i

            for row in rows:
                cols = row.find_all(['td', 'th'])
                if all(c.name == 'th' for c in cols): continue
                
                if len(cols) > max(final_n_idx, final_m_idx):
                    num_text = cols[final_n_idx].get_text(separator=" ", strip=True)
                    msg_text = cols[final_m_idx].get_text(separator=" ", strip=True)
                    
                    clean_num = re.sub(r'\D', '', num_text)
                    if clean_num and 5 <= len(clean_num) <= 18:
                        otp = extract_otp_code(msg_text)
                        if otp and len(msg_text) > 4:
                            results.append({"number": clean_num, "message": msg_text, "otp": otp})
        _all_rows = []
        for table in tables:
            for row in table.find_all('tr'):
                cols = row.find_all(['td', 'th'])
                if cols and not all(c.name == 'th' for c in cols):
                    _all_rows.append([c.get_text(separator=" ", strip=True) for c in cols])
        _cpt_note(p, "html-table", _all_rows, n_idx, m_idx)
        if not results:
            results = _cpt_rescue(p, _all_rows)
                            
    return results, html_text

# Track active number sessions to expire them automatically
user_active_sessions = {}

def _owner_ttl():
    """Seconds a number stays 'owned' by the user who took it. Set from Admin Panel / Staff Console (minutes); env NUMBER_OWNER_TTL (seconds) is only the fallback."""
    try:
        m = float(bot_settings.get("number_owner_ttl", 0) or 0)
        if m > 0:
            return int(m * 60)
    except (TypeError, ValueError):
        pass
    return int(os.environ.get("NUMBER_OWNER_TTL", "1800") or 1800)
_owner_lock = threading.RLock()
_BOOT_TS = time.time()


_NON_DIGIT = re.compile(r"\D")


def _clean_num(n):
    return _NON_DIGIT.sub("", str(n))


_OWNED_CACHE = {"ts": 0.0, "nums": frozenset(), "tails": frozenset()}


def number_is_owned(num):
    """FAST yes/no: does any user currently hold this number? (a set rebuilt at most every 2 s - safe to call for every row of a big OTP list;
    the full find_number_owners() loops over every session and was far too slow to call per row)"""
    c = _clean_num(num)
    if not c:
        return False
    now = time.time()
    if now - _OWNED_CACHE["ts"] > 2.0:
        nums, tails = set(), set()
        ttl = _owner_ttl()
        with _owner_lock:
            for s_ in list(user_active_sessions.values()):
                ts = s_.get("ts", {})
                for n in s_.get("nums", []):
                    cn = _clean_num(n)
                    t = ts.get(cn)
                    if t is None or now - t <= ttl:
                        nums.add(cn)
                        if len(cn) >= 9:
                            tails.add(cn[-9:])
            for k in list(nexa_assigned_numbers.keys()):
                cn = _clean_num(k)
                nums.add(cn)
                if len(cn) >= 9:
                    tails.add(cn[-9:])
        _OWNED_CACHE.update(ts=now, nums=frozenset(nums), tails=frozenset(tails))
    return c in _OWNED_CACHE["nums"] or (len(c) >= 9 and c[-9:] in _OWNED_CACHE["tails"])


def add_active_session(chat_id, msg_id, nums):
    """একাধিক সক্রিয় নম্বর একসাথে ট্র্যাক রাখে (নতুন নেওয়া নম্বর আগেরটাকে expire করে না).
    🔒 OTP-mix-up fix: a number is now OWNED by the last user who took it. When NUM/SHARE is 1 the number is removed from every other user's
    session (before, old holders kept it forever and also received the new holder's OTP). Every claim is time-stamped (NUMBER_OWNER_TTL)."""
    now = time.time()
    with _owner_lock:
        exclusive = int(bot_settings.get("num_share", 1) or 1) <= 1
        sess = user_active_sessions.get(chat_id)
        if not sess:
            sess = user_active_sessions[chat_id] = {"msg_id": msg_id, "nums": [], "ts": {}}
        sess.setdefault("ts", {})
        sess["msg_id"] = msg_id
        for n in nums:
            c = _clean_num(n)
            if not c:
                continue
            if exclusive:
                for uid, other in list(user_active_sessions.items()):
                    if uid == chat_id:
                        continue
                    other["nums"] = [x for x in other.get("nums", []) if _clean_num(x) != c]
                    other.get("ts", {}).pop(c, None)
                for k in list(nexa_assigned_numbers.keys()):
                    if _clean_num(k) == c and nexa_assigned_numbers.get(k) != chat_id:
                        nexa_assigned_numbers[k] = chat_id
            if not any(_clean_num(x) == c for x in sess["nums"]):
                sess["nums"].append(n)
            sess["ts"][c] = now
        # forget this user's very old numbers + keep the list short
        for x in list(sess["nums"]):
            t = sess["ts"].get(_clean_num(x))
            if t is not None and now - t > _owner_ttl():
                sess["nums"].remove(x)
                sess["ts"].pop(_clean_num(x), None)
        if len(sess["nums"]) > 60:
            for x in sess["nums"][:-60]:
                sess["ts"].pop(_clean_num(x), None)
            sess["nums"] = sess["nums"][-60:]


_TAIL_IDX = {"ts": 0.0, "map": {}}


def _tail_index():
    """last-9-digits -> (last user who took it | None) for every number in the local stock. Cached for 2 minutes (the stock can be big)."""
    now = time.time()
    if now - _TAIL_IDX["ts"] > 120:
        m = {}
        try:
            for b_data in list(number_batches.values()):
                for n_obj in b_data.get("numbers", []):
                    cn = _clean_num(n_obj.get("num", ""))
                    if len(cn) >= 9:
                        ub = n_obj.get("used_by")
                        m[cn[-9:]] = ub[-1] if ub else m.get(cn[-9:])
        except Exception:
            pass
        _TAIL_IDX["map"] = m
        _TAIL_IDX["ts"] = now
    return _TAIL_IDX["map"]


def find_number_owners(num):
    """Who should receive the OTP of `num`?  Only the user(s) who currently hold it (newest claim wins when NUM/SHARE=1).
    Returns [] when nobody holds it (OTP then only goes to the group)."""
    c = _clean_num(num)
    if not c:
        return []
    now = time.time()
    found = []
    with _owner_lock:
        for uid, s_ in list(user_active_sessions.items()):
            ts = s_.get("ts", {})
            for n in s_.get("nums", []):
                if _clean_num(n) == c:
                    t = ts.get(c)
                    if t is None or now - t <= _owner_ttl():
                        found.append((t or 0, uid))
                    break
        if not found:
            for k, o in list(nexa_assigned_numbers.items()):     # persisted fallback (survives a restart)
                if _clean_num(k) == c:
                    return [o]
            # 🔎 same number written with a different country-code / leading-zero format (e.g. stock uploaded as 0171..., OTP arrives as 88017...):
            # compare the last 9 digits against the numbers users currently hold
            if len(c) >= 9:
                tail = c[-9:]
                for uid, s_ in list(user_active_sessions.items()):
                    ts = s_.get("ts", {})
                    for n in s_.get("nums", []):
                        cn = _clean_num(n)
                        if len(cn) >= 9 and cn[-9:] == tail:
                            t = ts.get(cn)
                            if t is None or now - t <= _owner_ttl():
                                found.append((t or 0, uid))
                            break
            if not found and time.time() - _BOOT_TS < _owner_ttl() and len(c) >= 9:
                # 🔁 the bot restarted a moment ago, so the in-memory list is empty: fall back to the persisted "who took this number" record
                try:
                    _o = _tail_index().get(c[-9:])
                    if _o:
                        return [_o]
                except Exception:
                    pass
            if not found and len(c) >= 9 and c[-9:] in _tail_index():
                # (only numbers that exist in OUR stock are worth a log line - the global feed also contains other people's numbers, which is normal)
                try:
                    holders = sum(1 for s_ in user_active_sessions.values() if s_.get("nums"))
                    _warn_every("noowner_" + c[-7:], f"📭 OTP for ...{c[-7:]} has NO owner: {holders} user(s) hold numbers, none matches "
                                                     f"(number not registered to a user, expired after {int(_owner_ttl() // 60)} min, or the bot restarted since it was given).", 60)
                except Exception:
                    pass
            if not found:
                return []
    found.sort(key=lambda x: x[0], reverse=True)
    if int(bot_settings.get("num_share", 1) or 1) <= 1:
        return [found[0][1]]
    return [u for _, u in found]

_BOT_LOAD_FAILED = False
_BOT_BASE = {"w": 0, "snap": 0.0}


def _bot_data_weight(set_base=False):
    """Rough 'how much data is there' number (batches + numbers + panels + flags + services). Used only to detect a sudden big drop."""
    try:
        w = len(number_batches) + sum(len(b.get("numbers", [])) for b in number_batches.values()) // 20 \
            + len(bot_settings.get("panels", [])) * 5 + len(bot_settings.get("premium_flags", {})) // 5 \
            + len(bot_settings.get("custom_messages", {}))
    except Exception:
        w = 0
    if set_base:
        _BOT_BASE["w"] = w
    return w


def load_db():
    global bot_settings, number_batches, used_numbers_list, total_uploaded_stats, total_assigned_stats, recent_traffic, otp_received_numbers, otp_received_order, number_source_map, nexa_assigned_numbers
    # 🌟 Try MongoDB first, fall back to local JSON file
    data = mongo_load_doc("bot_data", None, strict=True)
    if data is None and mongo_db is None and os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, "r", encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            print(f"❌ Error loading local DB: {e}")
            data = None
    if data:
        try:
            saved_settings = data.get("bot_settings", {})
            for key, val in saved_settings.items():
                if key == "custom_messages":
                    for m_key, m_val in val.items():
                        bot_settings["custom_messages"][m_key] = m_val
                else:
                    bot_settings[key] = val

            # Replace the former owner ID in persisted admin settings; preserve other admins.
            try:
                _admins = bot_settings.get("admins", [])
                bot_settings["admins"] = list(dict.fromkeys(
                    OWNER_ID if int(a) == 8351562732 else int(a) for a in _admins
                ))
                if OWNER_ID not in bot_settings["admins"]:
                    bot_settings["admins"].append(OWNER_ID)
            except Exception:
                bot_settings["admins"] = [OWNER_ID]
                    
            # Update configured numeric OTP-forwarding chat IDs to the requested group.
            try:
                _fw_groups = bot_settings.get("fw_groups", [])
                _updated_fw = []
                _target_present = False
                for _entry in _fw_groups:
                    if isinstance(_entry, dict):
                        _entry = dict(_entry)
                        _old_chat = str(_entry.get("chat_id", "")).strip()
                        if _old_chat.startswith("-") and _old_chat[1:].isdigit():
                            _entry["chat_id"] = "-1005850846917"
                        if str(_entry.get("chat_id", "")) == "-1005850846917":
                            if _target_present:
                                continue
                            _target_present = True
                    _updated_fw.append(_entry)
                if not _target_present:
                    _updated_fw.append({"chat_id": "-1005850846917", "buttons": []})
                bot_settings["fw_groups"] = _updated_fw
            except Exception:
                bot_settings["fw_groups"] = [{"chat_id": "-1005850846917", "buttons": []}]

            for m_key, m_val in DEFAULT_CUSTOM_MESSAGES.items():
                if m_key not in bot_settings["custom_messages"]:
                    bot_settings["custom_messages"][m_key] = copy.deepcopy(m_val)
                    
            number_batches = data.get("number_batches", {})
            used_numbers_list = data.get("used_numbers_list", [])
            total_uploaded_stats = data.get("total_uploaded_stats", 0)
            total_assigned_stats = data.get("total_assigned_stats", 0)
            recent_traffic = data.get("recent_traffic", [])
            nexa_assigned_numbers = data.get("nexa_assigned_numbers", {})
            number_source_map = data.get("number_source_map", {}) or {}
            loaded_otp_nums = data.get("otp_received_numbers", [])
            if len(loaded_otp_nums) > OTP_RECEIVED_CAP:
                loaded_otp_nums = loaded_otp_nums[-OTP_RECEIVED_CAP:]  # keep most recent only
            otp_received_numbers = set(loaded_otp_nums)
            otp_received_order = deque(loaded_otp_nums)
            # Migrate old fj_channels format (plain strings) to new dict format
            migrated = False
            new_fj = []
            for entry in bot_settings.get("fj_channels", []):
                if isinstance(entry, str):
                    new_fj.append({"chat_id": entry, "type": "channel", "title": entry, "invite_link": "", "is_private": False})
                    migrated = True
                else:
                    new_fj.append(entry)
            if migrated:
                bot_settings["fj_channels"] = new_fj

            # Migrate old Bangladesh/BDT settings to India/INR
            inr_migrated = False
            # Fix w_methods if still old (UPI/Paytm/USDT/bKash/Nagad)
            old_methods = bot_settings.get("w_methods", [])
            if any(m.lower() in ["upi", "paytm"] or "usdt" in m.lower() for m in old_methods):
                bot_settings["w_methods"] = ["bKash", "Nagad", "Rocket", "Binance"]
                inr_migrated = True
            # Fix premium_apps যদি এখনো পুরনো 🚫 char থাকে (custom emoji সরানোর আগের data)
            p_apps = bot_settings.get("premium_apps", {})
            if p_apps.get("FACEBOOK", {}).get("char") == "🚫":
                p_apps["FACEBOOK"]["char"] = "📘"
                inr_migrated = True
            if p_apps.get("WHATSAPP", {}).get("char") == "🚫":
                p_apps["WHATSAPP"]["char"] = "💬"
                inr_migrated = True
            bot_settings["premium_apps"] = p_apps

            # premium_flags এ নতুন যোগ হওয়া দেশের কোড merge করা (পুরনো সীমিত তালিকা থাকলে)
            p_flags = bot_settings.get("premium_flags", {})
            if len(p_flags) < 10:  # পুরনো ছোট তালিকা (৪টা) হলে নতুন বড় ডিফল্ট merge করি
                for code, data in DEFAULT_PREMIUM_FLAGS.items():
                    if code not in p_flags:
                        p_flags[code] = data
                bot_settings["premium_flags"] = p_flags
                inr_migrated = True

            # Fix support_link / otp_link / channel_link যদি এখনো পুরনো placeholder থাকে
            if bot_settings.get("support_link") in ("https://t.me/your_support", "", None):
                bot_settings["support_link"] = "https://t.me/raj7hd"
                inr_migrated = True
            if bot_settings.get("otp_link") in ("https://t.me/your_otp_group", "", None):
                bot_settings["otp_link"] = "https://t.me/rajotpg"
                inr_migrated = True
            if bot_settings.get("channel_link") in ("https://t.me/your_otp_group", "", None):
                bot_settings["channel_link"] = "https://t.me/raj7hd"
                inr_migrated = True

            print("✅ DB Loaded Successfully!")
            _bot_data_weight(set_base=True)
        except Exception as e:
            global _BOT_LOAD_FAILED
            _BOT_LOAD_FAILED = True      # 🛡 half-loaded data must NEVER overwrite the good copy in MongoDB
            print(f"❌ Error loading DB: {e}")
            print("🛑 bot_data saving is PAUSED so the good copy in MongoDB is not overwritten. Fix the error and redeploy (a backup snapshot was taken).")
            try: backup_snapshot("load-error")
            except Exception: pass

_db_save_lock = threading.Lock()

_RETRY = set()


def _retry_later(name, fn, delay=30):
    """A failed Mongo write is tried again in `delay` seconds (once at a time) instead of waiting for the next change."""
    if name in _RETRY or not leader_ok():
        return
    _RETRY.add(name)
    def run():
        _RETRY.discard(name)
        fn()
    t = threading.Timer(delay, run)
    t.daemon = True
    t.start()


DB_SAVE_INTERVAL = float(os.environ.get("DB_SAVE_INTERVAL", "10") or 0)   # seconds; 0 = write on every save_db() like before
_db_sched_lock = threading.Lock()
_db_last_save = 0.0
_db_timer = None


def _save_db_now():
    settings_to_save = dict(bot_settings)
    local_data = {
        "bot_settings": settings_to_save,
        "number_batches": number_batches,
        "used_numbers_list": used_numbers_list,
        "total_uploaded_stats": total_uploaded_stats,
        "total_assigned_stats": total_assigned_stats,
        "recent_traffic": recent_traffic,
        "nexa_assigned_numbers": nexa_assigned_numbers,
        "number_source_map": number_source_map,
        "otp_received_numbers": list(otp_received_numbers) if otp_received_numbers else []
    }
    with _db_save_lock:  # 🛡 একাধিক থ্রেড একসাথে ফাইলে লিখলে ডেটা corrupt হতে পারতো — এখন একবারে একটাই লিখবে
        try:
            # 🛡 অন্য থ্রেড (বট/Staff Console) সেই মুহূর্তে dict বদলালে "dictionary changed size during iteration" হয়ে সেভটাই হারিয়ে যেত — তাই কয়েকবার চেষ্টা করা হয়
            text = None
            for _try in range(6):
                try:
                    text = json.dumps(local_data, separators=(",", ":"))
                    break
                except RuntimeError:
                    time.sleep(0.03)
            if text is None:
                raise RuntimeError("data kept changing while saving")
            tmp_file = DB_FILE + ".tmp"            # 🛡 আগে অস্থায়ী ফাইলে লিখে তারপর বদলানো — মাঝপথে বন্ধ হলেও আসল ফাইল নষ্ট হয় না
            with open(tmp_file, "w", encoding='utf-8') as f:
                f.write(text)
            os.replace(tmp_file, DB_FILE)
        except Exception as e:
            print(f"⚠️ Local DB save failed: {e}")
        if _BOT_LOAD_FAILED:
            _warn_every("loadfail", "🛑 bot_data NOT saved to MongoDB: the last load failed, saving stays paused to protect your data.", 120)
            return
        if len(text) > 12_000_000:
            _warn_every("bigdoc", f"⚠️ bot_data is {len(text)//1048576} MB - MongoDB's limit is 16 MB per document. Clean up old batches soon.", 600)
        try:    # 🛡 a sudden big drop in data -> keep a restorable snapshot of the current Mongo copy first (never blocks the save)
            _w, _b = _bot_data_weight(), _BOT_BASE["w"]
            if _b >= 20 and _w < _b * 0.5 and time.time() - _BOT_BASE["snap"] > 600:
                _BOT_BASE["snap"] = time.time()
                print(f"🛡 Data dropped from weight {_b} to {_w} - taking a backup snapshot before saving.")
                backup_snapshot("pre-shrink")
        except Exception:
            pass
        if not mongo_save_doc("bot_data", local_data):  # 🌟 Also save permanently to MongoDB (no-op if not configured)
            _retry_later("bot_data", _save_db_now)
        else:
            _bot_data_weight(set_base=True)

save_local_db = _save_db_now      # old name still works


def _db_trailing():
    global _db_timer, _db_last_save
    with _db_sched_lock:
        _db_timer = None
        _db_last_save = time.time()
    _save_db_now()


def save_db():
    """Persist everything. The FIRST save after a quiet period is written immediately; further saves within DB_SAVE_INTERVAL seconds
    are merged into one trailing write (so a burst of 50 changes = 2 writes, not 50). Nothing is lost: the trailing write always
    contains the latest data, and flush_db() runs on shutdown."""
    global _db_last_save, _db_timer
    if DB_SAVE_INTERVAL <= 0:
        _save_db_now()
        return
    now = time.time()
    with _db_sched_lock:
        if _db_timer is None and now - _db_last_save >= DB_SAVE_INTERVAL:
            _db_last_save = now
            write_now = True
        else:
            write_now = False
            if _db_timer is None:
                _db_timer = threading.Timer(max(0.2, DB_SAVE_INTERVAL - (now - _db_last_save)), _db_trailing)
                _db_timer.daemon = True
                _db_timer.start()
    if write_now:
        threading.Thread(target=_save_db_now, daemon=True, name="db-save").start()      # ~1 s Mongo write must not hold up OTP delivery


def flush_db():
    """Write any pending data right now (called on shutdown / SIGTERM)."""
    global _db_timer
    with _db_sched_lock:
        t = _db_timer
        _db_timer = None
    if t is not None:
        t.cancel()
    _save_db_now()          # always: it waits for any write still running, then writes the latest data


try:
    import atexit, signal
    def _shutdown_flush():
        try:
            flush_db()
        except Exception:
            pass
        for nm in ("_USERS_SAVER", "_WITHDRAWALS_SAVER"):
            try:
                globals()[nm].flush()
            except Exception:
                pass
        try:
            release_lease()
        except Exception:
            pass
    atexit.register(_shutdown_flush)

    def _on_sigterm(signum, frame):
        th = threading.Thread(target=_shutdown_flush, daemon=True)
        th.start()
        th.join(10)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)
    signal.signal(signal.SIGTERM, _on_sigterm)
except Exception:                # not the main thread / platform without signals - atexit alone is fine
    pass

acquire_leadership()          # only ONE instance may work at a time (see above) - then load the latest data
load_db()
upgrade_legacy_default_messages()

user_states = {}
temp_data = {}
user_cooldowns = {}
pending_withdrawals = {}

# ==========================================
# Telegram API & Helpers
# ==========================================
def _new_tg_session(pool=64):
    s_ = requests.Session()
    try:
        from requests.adapters import HTTPAdapter
        s_.mount("https://", HTTPAdapter(pool_connections=8, pool_maxsize=pool))
    except Exception:
        pass
    return s_


tg_session = _new_tg_session(64)          # 🌟 Keep-Alive Connection for sendMessage / editMessage ... (Makes bot 10x faster)
tg_poll_session = _new_tg_session(2)      # ONLY for the getUpdates long poll: a stuck poll can never block OTP posts, and it can be rebuilt on its own


def _reset_tg_poll_session():
    """A broken keep-alive connection is the usual reason for repeated 'Read timed out' / 'Bad Gateway' on getUpdates -> start a fresh TCP/TLS connection."""
    global tg_poll_session
    try:
        tg_poll_session.close()
    except Exception:
        pass
    tg_poll_session = _new_tg_session(2)

def api_call(method, payload=None, _retry=True, timeout=15, _plain_retry=True, _net_tries=0):
    url = f"{BASE_URL}/{method}"
    try:
        # 🎨 Admin Panel > Color Settings এর mode অনুযায়ী পাঠানোর ঠিক আগে button color adjust করা হয়
        if payload and payload.get("reply_markup"):
            payload = dict(payload)
            payload["reply_markup"] = _finalize_markup(payload["reply_markup"])
        # 🌟 timeout parametrized — getUpdates এর মতো long-poll কলের জন্য বেশি সময় দরকার,
        # সেই সময়টুকু না দিলে Telegram এর নিজের timeout শেষ হওয়ার আগেই আমাদের request নিজে থেকে timeout করে ফেলে,
        # যা "Read timed out" নামে বারবার log এ error দেখায় যদিও আসলে কোনো সমস্যা হয়নি।
        _t0 = time.time()
        _is_poll = str(method).startswith("getUpdates")
        res = (tg_poll_session if _is_poll else tg_session).post(url, json=payload, timeout=timeout)
        if not _is_poll:      # getUpdates is a long poll - its duration says nothing about latency
            lat_record("telegram", (time.time() - _t0) * 1000, ok=bool(res.ok))
        data = res.json()
        # 🛟 Telegram / gateway hiccup (5xx, Bad Gateway): try again a moment later instead of silently losing the OTP message
        if not _is_poll and not data.get("ok") and int(data.get("error_code", 0) or 0) >= 500 and _net_tries < 3:
            time.sleep(0.5 * (_net_tries + 1))
            return api_call(method, payload, _retry=_retry, timeout=timeout, _plain_retry=_plain_retry, _net_tries=_net_tries + 1)
        # 🌟 Telegram rate-limit (429) হলে নির্দেশিত সময় অপেক্ষা করে একবার retry করা হয় — silent message-loss ঠেকাতে
        if _retry and not data.get("ok") and data.get("error_code") == 429:
            retry_after = data.get("parameters", {}).get("retry_after", 2)
            time.sleep(min(retry_after, 15) + 0.5)
            return api_call(method, payload, _retry=False, timeout=timeout, _plain_retry=_plain_retry)
        # 🛟 Safety net: custom emoji এর কারণে মেসেজ reject হলে <tg-emoji> সরিয়ে সাধারণ emoji দিয়ে আবার পাঠানো — মেসেজ যেন হারিয়ে না যায়
        if _plain_retry and not data.get("ok") and method in ("sendMessage", "editMessageText", "sendPhoto"):
            _desc = str(data.get("description", "")).lower()
            _key = "text" if method != "sendPhoto" else "caption"
            _txt = str((payload or {}).get(_key, ""))
            _bad_icon = "icon_custom_emoji_id" in _desc
            if _bad_icon or ("<tg-emoji" in _txt and ("entit" in _desc or "emoji" in _desc or "parse" in _desc)):
                payload = dict(payload)
                payload[_key] = re.sub(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", r"\1", _txt, flags=re.S)
                if _bad_icon and payload.get("reply_markup"):   # 🛟 বাটনের icon নিয়েই সমস্যা হলে সব icon সরিয়ে আবার পাঠানো — বাটন যেন কাজ করে
                    _rm = copy.deepcopy(payload["reply_markup"])
                    for _row in _rm.get("inline_keyboard", []):
                        for _b in _row:
                            if isinstance(_b, dict): _b.pop("icon_custom_emoji_id", None)
                    payload["reply_markup"] = _rm
                print(f"⚠️ {method}: custom emoji rejected ({_desc[:60]}) — retrying with plain emoji")
                return api_call(method, payload, _retry=_retry, timeout=timeout, _plain_retry=False)
        # 🛟 Telegram যেকোনো কারণে reject করলে (ok: False) — আগে এটা চুপচাপ হারিয়ে যেত (নাম্বার allocate/used হয়ে যেত
        # কিন্তু মেসেজ কখনো আপডেট হতো না, কোনো log ছাড়াই)। এখন থেকে সব ধরনের ব্যর্থতা Render/হোস্টিং Logs-এ দেখা যাবে।
        if not data.get("ok"):
            print(f"🔥 [TELEGRAM API REJECTED] {method}: {data.get('description', data)} | chat_id={((payload or {}).get('chat_id'))} message_id={((payload or {}).get('message_id'))}")
        return data
    except Exception as e:
        if not str(method).startswith("getUpdates") and _net_tries < 3:
            # network error / timeout / non-JSON "Bad Gateway" page: retry (sendMessage etc.) so an OTP post is not lost
            print(f"⚠️ api_call({method}) failed ({_net_err_text(e)}) - retry {_net_tries + 1}/3")
            time.sleep(0.5 * (_net_tries + 1))
            return api_call(method, payload, _retry=_retry, timeout=timeout, _plain_retry=_plain_retry, _net_tries=_net_tries + 1)
        print(f"⚠️ api_call({method}) failed: {_net_err_text(e)}")
        return {}

def send_message(chat_id, text, reply_markup=None, parse_mode="HTML"):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode, "disable_web_page_preview": True}
    if reply_markup: payload["reply_markup"] = reply_markup
    return api_call("sendMessage", payload)

def send_photo(chat_id, photo_url_or_file_id, caption="", reply_markup=None, parse_mode="HTML"):
    payload = {"chat_id": chat_id, "photo": photo_url_or_file_id, "caption": caption, "parse_mode": parse_mode}
    if reply_markup: payload["reply_markup"] = reply_markup
    return api_call("sendPhoto", payload)

def _strip_invalid_url_buttons(markup):
    """🛟 কোনো বাটনের 'url' যদি http(s):// দিয়ে শুরু না হয় (যেমন ভুলভাবে chat_id বসে গেছে — otp_link-এ এটাই হয়েছিল),
    সেই বাটন থেকে url বাদ দেয় (callback_data থাকলে সেটা থাকে, নাহলে বাটনটা ignore-callback এ বদলে যায়) — পুরো মেসেজ
    বার বার reject হওয়া বন্ধ করার জন্য। মূল কারণ (ভুল link) এখনো ঠিক করতে হবে Admin Panel থেকে।"""
    new_rows = []
    for row in markup.get("inline_keyboard", []):
        new_row = []
        for b in row:
            if "url" in b and not re.match(r'^https?://', str(b["url"])):
                b = {k: v for k, v in b.items() if k != "url"}
                if "callback_data" not in b:
                    b["callback_data"] = "ignore"
            new_row.append(b)
        new_rows.append(new_row)
    return {"inline_keyboard": new_rows}


def edit_message_safe(chat_id, message_id, text, reply_markup=None):
    """🛟 নাম্বার দেওয়ার মূল মেসেজ (local/Nexa/VoltX/YEHUB — সব উৎসের জন্য common) — Telegram যদি কোনো কারণে
    পুরো (style/icon সহ) reply_markup reject করে, সেটা silently miss হয়ে "number used কিন্তু screen আপডেট হয়নি"
    এমন অবস্থায় না গিয়ে ধাপে ধাপে সহজ করে retry করে: ১) style/icon বাদ দিয়ে, ২) তাও ব্যর্থ হলে ভুল url (যেমন chat_id
    বসে থাকা otp_link) বাটন থেকে বাদ দিয়ে। তাতে ইউজার অন্তত নাম্বারটা দেখতে পাবে।"""
    res = edit_message(chat_id, message_id, text, reply_markup=reply_markup)
    if res.get("ok") or not reply_markup:
        return res
    plain_kb = {"inline_keyboard": [
        [{k: v for k, v in b.items() if k not in ("style", "icon_custom_emoji_id")} for b in row]
        for row in reply_markup.get("inline_keyboard", [])
    ]}
    print(f"⚠️ edit_message_safe: full markup rejected, retrying with plain buttons (chat_id={chat_id}, message_id={message_id})")
    res2 = edit_message(chat_id, message_id, text, reply_markup=plain_kb)
    if res2.get("ok"):
        return res2
    safe_kb = _strip_invalid_url_buttons(plain_kb)
    print(f"⚠️ edit_message_safe: still rejected, stripping invalid button URLs and retrying (chat_id={chat_id}, message_id={message_id}) — আসল কারণ ঠিক করতে Admin Panel-এর OTP Group link চেক করুন।")
    return edit_message(chat_id, message_id, text, reply_markup=safe_kb)


def edit_message(chat_id, message_id, text, reply_markup=None, parse_mode="HTML"):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": parse_mode, "disable_web_page_preview": True}
    if reply_markup: payload["reply_markup"] = reply_markup
    return api_call("editMessageText", payload)

def edit_message_markup(chat_id, message_id, reply_markup):
    """শুধু বাটন (reply_markup) বদলায়, মূল টেক্সট অপরিবর্তিত থাকে — Remove CC টগলের জন্য।"""
    return api_call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup})

def delete_message(chat_id, message_id):
    return api_call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

def answer_callback(callback_id, text="", show_alert=False):
    api_call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text, "show_alert": show_alert})

def send_document(chat_id, filename, text_content):
    url = f"{BASE_URL}/sendDocument"
    files = {'document': (filename, text_content)}
    data = {'chat_id': chat_id}
    try: requests.post(url, data=data, files=files, timeout=20)
    except Exception as e:
        print(f"⚠️ send_document failed: {e}")

def generate_emoji_txt(mode, source=None):
    """Admin Panel-এর Download Flags/Services বাটনের জন্য .txt কন্টেন্ট বানায়। source না দিলে সক্রিয় (live) সেট থেকে বানায়,
    দিলে সেই dict (যেমন Premium বা Normal ব্যাকআপ) থেকে বানায় — একই format, তাই আবার upload করা যায়।"""
    lines = []
    if mode == "flags":
        data_src = source if source is not None else bot_settings.get("premium_flags", {})
        for code, data in data_src.items():
            name = data.get("name", "")
            iso = data.get("iso", "XX")
            char = data.get("char", "🌍")
            eid = data.get("id", "")
            lines.append(f'{name} ({code})({iso}) {json.dumps({"emoji": char, "id": eid}, ensure_ascii=False)}')
    else:  # apps
        data_src = source if source is not None else bot_settings.get("premium_apps", {})
        for name, data in data_src.items():
            disp_name = data.get("name", name)
            char = data.get("char", "📱")
            eid = data.get("id", "")
            lines.append(f'{disp_name} {json.dumps({"emoji": char, "id": eid}, ensure_ascii=False)}')
    return "\n".join(lines) if lines else None

# 🌟 Local User List for Broadcasts
all_known_users = set()

def sync_users_list():
    global all_known_users
    try:
        mongo_list = mongo_load_doc("users_list", None)
        if mongo_list is not None:
            all_known_users = set(mongo_list)
        elif os.path.exists("users_list.json"):
            with open("users_list.json", "r") as f:
                all_known_users = set(json.load(f))
        if not all_known_users and local_users_db:
            all_known_users = set(local_users_db.keys())
            with open("users_list.json", "w") as f:
                json.dump(list(all_known_users), f)
            mongo_save_doc("users_list", list(all_known_users))
    except: pass

threading.Thread(target=sync_users_list, daemon=True).start()


def _print_public_ip():
    """One tiny request at startup: the public IP this server uses for outgoing calls (panels that block unknown IPs, MongoDB Atlas allow-list ...)."""
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            ip = requests.get(url, timeout=6).text.strip()
            if re.fullmatch(r"[0-9a-fA-F:.]{7,45}", ip):
                print(f"🌐 This server's public (outgoing) IP: {ip}")
                return
        except Exception:
            continue
    print("🌐 Could not detect this server's public IP.")


threading.Thread(target=_print_public_ip, daemon=True).start()
threading.Thread(target=_backup_loop, daemon=True).start() if mongo_db is not None else None

def _save_users_list():
    try:
        with open("users_list.json", "w") as f:
            json.dump(list(all_known_users), f)
    except: pass
    mongo_save_doc("users_list", list(all_known_users))

def register_user_local(uid):
    uid_str = str(uid)
    if uid_str not in all_known_users:
        all_known_users.add(uid_str)
        # 🌟 Non-blocking background save (Prevents lag)
        threading.Thread(target=_save_users_list, daemon=True).start()


# ==========================================
# 🌟 User & Withdrawal Database (Local + MongoDB)
# ==========================================
USERS_DB_FILE = "users_db.json"
WITHDRAWALS_DB_FILE = "withdrawals_db.json"
local_users_db = {}
local_withdrawals_db = {}

def _load_local_users_db():
    global local_users_db, local_withdrawals_db
    # 🌟 Try MongoDB first
    mongo_users = mongo_load_doc("users_db", None, strict=True)
    if mongo_users is not None:
        local_users_db = mongo_users
    elif os.path.exists(USERS_DB_FILE):
        try:
            with open(USERS_DB_FILE, "r", encoding="utf-8") as f:
                local_users_db = json.load(f)
        except Exception as e:
            print(f"⚠️ Failed to load users DB: {e}")

    mongo_withdrawals = mongo_load_doc("withdrawals_db", None, strict=True)
    if mongo_withdrawals is not None:
        local_withdrawals_db = mongo_withdrawals
    elif os.path.exists(WITHDRAWALS_DB_FILE):
        try:
            with open(WITHDRAWALS_DB_FILE, "r", encoding="utf-8") as f:
                local_withdrawals_db = json.load(f)
        except Exception as e:
            print(f"⚠️ Failed to load withdrawals DB: {e}")

_users_db_save_lock = threading.Lock()
_withdrawals_db_save_lock = threading.Lock()

class _Coalescer:
    """First call writes at once, calls within DB_SAVE_INTERVAL seconds are merged into one trailing write (the latest data)."""
    def __init__(self, fn):
        self.fn, self.lock, self.last, self.timer = fn, threading.Lock(), 0.0, None

    def request(self):
        iv = DB_SAVE_INTERVAL
        if iv <= 0:
            return self.fn()
        now = time.time()
        with self.lock:
            if self.timer is None and now - self.last >= iv:
                self.last, write = now, True
            else:
                write = False
                if self.timer is None:
                    self.timer = threading.Timer(max(0.2, iv - (now - self.last)), self._trail)
                    self.timer.daemon = True
                    self.timer.start()
        if write:
            self.fn()

    def _trail(self):
        with self.lock:
            self.timer, self.last = None, time.time()
        self.fn()

    def flush(self, force=False):
        with self.lock:
            t, self.timer = self.timer, None
        if t is not None:
            t.cancel()
        if t is not None or force:
            self.fn()


def _save_local_users_db_now():
    with _users_db_save_lock:  # 🛡 একাধিক থ্রেড (একসাথে অনেক OTP আসলে) একই সময়ে ফাইল/Mongo তে লিখলে ডেটা corrupt বা lost update হতে পারতো
        try:
            with open(USERS_DB_FILE, "w", encoding="utf-8") as f:
                json.dump(local_users_db, f, separators=(",", ":"))
        except: pass
        if not mongo_save_doc("users_db", local_users_db):
            _retry_later("users_db", _save_local_users_db_now)


_USERS_SAVER = _Coalescer(_save_local_users_db_now)


def _save_local_users_db():
    _USERS_SAVER.request()

def _save_local_withdrawals_db_now():
    with _withdrawals_db_save_lock:
        try:
            with open(WITHDRAWALS_DB_FILE, "w", encoding="utf-8") as f:
                json.dump(local_withdrawals_db, f, separators=(",", ":"))
        except: pass
        if not mongo_save_doc("withdrawals_db", local_withdrawals_db):
            _retry_later("withdrawals_db", _save_local_withdrawals_db_now)


_WITHDRAWALS_SAVER = _Coalescer(_save_local_withdrawals_db_now)


def _save_local_withdrawals_db():
    _WITHDRAWALS_SAVER.request()

_load_local_users_db()

def _get_local_user(user_id):
    uid = str(user_id)
    if uid not in local_users_db:
        local_users_db[uid] = {"user_id": int(user_id), "balance": 0.0, "total_refers": 0, "total_otps": 0, "refer_income": 0.0, "today_otps": 0, "today_date": "", "week_otps": 0, "week_key": "", "banned": False, "verified": False}
        threading.Thread(target=_save_local_users_db, daemon=True).start()
    return local_users_db[uid]

_NAME_MISS = {}      # uid -> time of a failed name lookup (not retried for 1 hour)


def remember_user_name(frm):
    """Keep each user's Telegram display name (so leaderboards can show a NAME instead of 'User 123456789')."""
    try:
        if not isinstance(frm, dict) or not frm.get("id"):
            return
        name = " ".join(x for x in (frm.get("first_name", ""), frm.get("last_name", "")) if x).strip()
        if not name and frm.get("username"):
            name = "@" + frm["username"]
        name = name[:40]
        if not name:
            return
        d = local_users_db.get(str(frm["id"]))
        if d is not None and d.get("name") == name:
            return
        _update_local_user(frm["id"], {"name": name})
    except Exception:
        pass


def _display_name(uid):
    """Stored name, else ask Telegram once (getChat) and remember it. Returns '' when unknown."""
    d = local_users_db.get(str(uid), {})
    if d.get("name"):
        return d["name"]
    if time.time() - _NAME_MISS.get(str(uid), 0) < 3600:
        return ""
    try:
        res = api_call("getChat", {"chat_id": int(uid)})
        if res.get("ok"):
            r = res["result"]
            name = " ".join(x for x in (r.get("first_name", ""), r.get("last_name", "")) if x).strip() or (("@" + r["username"]) if r.get("username") else "")
            name = name[:40]
            if name:
                _update_local_user(uid, {"name": name})
                return name
    except Exception:
        pass
    _NAME_MISS[str(uid)] = time.time()
    return ""


def lb_user_label(uid, viewer_uid=None):
    """Leaderboard entry: just the user's NAME. Only admins get a clickable link to the user's profile/inbox; everybody else sees plain text."""
    name = html.escape(_display_name(uid) or "Anonymous")
    try:
        if viewer_uid is not None and is_admin(int(viewer_uid)):
            return f"<a href='tg://user?id={uid}'>{name}</a>"
    except Exception:
        pass
    return name


def _update_local_user(user_id, updates):
    uid = str(user_id)
    if uid not in local_users_db:
        _get_local_user(user_id)
    local_users_db[uid].update(updates)
    threading.Thread(target=_save_local_users_db, daemon=True).start()

def _increment_local_user(user_id, field, amount):
    uid = str(user_id)
    if uid not in local_users_db:
        _get_local_user(user_id)
    local_users_db[uid][field] = local_users_db[uid].get(field, 0) + amount
    threading.Thread(target=_save_local_users_db, daemon=True).start()

def _get_iso_week_key(dt=None):
    """সপ্তাহের সংখ্যা বের করে — সোমবার শুরু, রবিবার শেষ (ISO week)।"""
    dt = dt or datetime.now()
    iso_year, iso_week, _ = dt.isocalendar()
    return f"{iso_year}-W{iso_week}"

def get_current_week_range_str():
    """চলতি সপ্তাহের সোমবার→রবিবার তারিখ ফরম্যাট করে দেয়।"""
    now = datetime.now()
    _, _, iso_weekday = now.isocalendar()
    monday = now - timedelta(days=iso_weekday - 1)
    sunday = monday + timedelta(days=6)
    return f"{monday.strftime('%d %b')} → {sunday.strftime('%d %b %Y')} — Sunday closing"

def _track_leaderboard_otp(user_id):
    """🌟 প্রতিদিন/সপ্তাহের OTP সংখ্যা স্বয়ংক্রিয়ভাবে রিসেট করে ট্র্যাক রাখে — LEADERBOARD ফিচারের জন্য।"""
    u = _get_local_user(user_id)
    today_str = datetime.now().strftime("%Y-%m-%d")
    week_str = _get_iso_week_key()
    if u.get("today_date") != today_str:
        u["today_date"] = today_str
        u["today_otps"] = 0
    u["today_otps"] = u.get("today_otps", 0) + 1
    if u.get("week_key") != week_str:
        u["week_key"] = week_str
        u["week_otps"] = 0
    u["week_otps"] = u.get("week_otps", 0) + 1
    threading.Thread(target=_save_local_users_db, daemon=True).start()

def _local_user_exists(user_id):
    return str(user_id) in local_users_db

def _save_local_withdrawal(req_id, data):
    local_withdrawals_db[req_id] = data
    local_withdrawals_db[req_id]["timestamp"] = time.time()
    threading.Thread(target=_save_local_withdrawals_db, daemon=True).start()

def _update_local_withdrawal(req_id, updates):
    if req_id in local_withdrawals_db:
        local_withdrawals_db[req_id].update(updates)
        threading.Thread(target=_save_local_withdrawals_db, daemon=True).start()

def broadcast_copymessage(from_chat_id, msg_id):
    success = 0
    failed = 0
    users = list(all_known_users)
    
    # 🌟 Dedicated Connection Pool for Broadcast (Fixes Port Exhaustion & Network Lag)
    b_session = requests.Session()
    url = f"{BASE_URL}/copyMessage"
    
    for user_id in users:
        payload = {"chat_id": user_id, "from_chat_id": from_chat_id, "message_id": msg_id}
        try:
            res = b_session.post(url, json=payload, timeout=5).json()
            if res.get("ok"): success += 1
            else: failed += 1
        except:
            failed += 1
        time.sleep(0.035) # Safe speed (28 msgs/sec) to prevent Telegram Ban
        
    send_message(from_chat_id, render_body_text(f"📢 <b>Broadcast Completed!</b>\n✅ Success: {success}\n❌ Failed: {failed}\n👥 Total Sent: {len(users)}"))

def render_body_text(text):
    """🛟 Telegram premium verified না হলে (Test Premium) — PEM constant বা GLOBAL_BODY_EMOJIS দিয়ে টেক্সটে আগে থেকে বসানো
    যেকোনো <tg-emoji> ট্যাগ প্লেইন emoji-তে নামিয়ে আনে, আর নতুন করে premium wrap করা হয় না — bot owner-এর Premium না থাকলে
    মেসেজের ভেতরে ভাঙা/generic icon দেখানোর ঝুঁকি এড়াতে। Verified হলে আগের মতোই কাজ করে।"""
    if not text: return str(text)
    text = _expand_emoji_tokens(str(text))
    if bot_settings.get("premium_verified") is not True:
        return re.sub(r'<tg-emoji[^>]*>(.*?)</tg-emoji>', r'\1', str(text), flags=re.S)
    _emap = _body_emoji_map()
    parts = re.split(r'(<tg-emoji.*?</tg-emoji>)', str(text))
    for i in range(len(parts)):
        if not parts[i].startswith('<tg-emoji'):
            for normal_emj, prem_id in _emap.items():
                if normal_emj and normal_emj in parts[i]:  # 🛡 খালি key থাকলে .replace("", ...) পুরো টেক্সট ভেঙে ফেলত — তাই গার্ড
                    parts[i] = parts[i].replace(normal_emj, f'<tg-emoji emoji-id="{prem_id}">{normal_emj}</tg-emoji>')
    return "".join(parts)

def extract_premium_html(msg):
    text = msg.get("text", msg.get("caption", ""))
    entities = msg.get("entities", msg.get("caption_entities", []))
    if not entities: return text
    try:
        b_text = text.encode('utf-16-le')
        c_entities = [e for e in entities if e.get("type") == "custom_emoji"]
        c_entities.sort(key=lambda x: x["offset"], reverse=True)
        for ent in c_entities:
            offset = ent["offset"] * 2
            length = ent["length"] * 2
            eid = ent["custom_emoji_id"]
            emoji_char = b_text[offset:offset+length].decode('utf-16-le')
            html_tag = f'<tg-emoji emoji-id="{eid}">{emoji_char}</tg-emoji>'
            replacement = html_tag.encode('utf-16-le')
            b_text = b_text[:offset] + replacement + b_text[offset+length:]
        return b_text.decode('utf-16-le')
    except Exception as e:
        return text 

def get_flag_info_from_num(num):
    clean = num.replace("+", "").replace(" ", "")
    sorted_codes = sorted(bot_settings.get("premium_flags", {}).keys(), key=len, reverse=True)
    for code in sorted_codes:
        if clean.startswith(code):
            data = bot_settings["premium_flags"][code]
            return data["char"], data.get("iso", "XX"), data.get("id")
    return "🌍", "XX", None

def get_flag_and_code(num):
    char, iso, _ = get_flag_info_from_num(num)
    return char, iso

def get_flag_info_html(num_or_iso):
    """Premium mode ON *এবং* Telegram verified premium গ্রহণ করছে (_prem_icons_ok) — তখনই <tg-emoji>।
    অন্য সব অবস্থায় (mode OFF, বা mode ON কিন্তু Telegram verify করেনি) — সব সময় নিরাপদ plain emoji, কোনো ID পাঠানো হয় না।"""
    use_prem = _prem_icons_ok()
    if len(num_or_iso) == 2:
        for code, data in bot_settings.get("premium_flags", {}).items():
            if data.get("iso") == num_or_iso:
                ch = data.get("char", "🌍")
                return _tg_emoji(ch, data["id"]) if (use_prem and data.get("id")) else ch
        return "🌍"

    char, _, eid = get_flag_info_from_num(num_or_iso)
    return _tg_emoji(char, eid) if (use_prem and eid) else char

LANG_FULL_NAMES = {
    "AR": "Arabic", "BN": "Bengali", "HI": "Hindi", "PA": "Punjabi", "GU": "Gujarati",
    "OR": "Odia", "TA": "Tamil", "TE": "Telugu", "KN": "Kannada", "ML": "Malayalam",
    "SI": "Sinhala", "TH": "Thai", "LO": "Lao", "BO": "Tibetan", "MY": "Burmese",
    "AM": "Amharic", "KM": "Khmer", "KA": "Georgian", "HY": "Armenian", "HE": "Hebrew",
    "EL": "Greek", "RU": "Russian", "ZH": "Chinese", "JA": "Japanese", "KO": "Korean",
    "ID": "Indonesian", "MS": "Malay", "VN": "Vietnamese", "TL": "Filipino",
    "ES": "Spanish", "PT": "Portuguese", "FR": "French", "DE": "German", "IT": "Italian",
    "PL": "Polish", "TR": "Turkish", "NL": "Dutch", "SV": "Swedish", "DA": "Danish",
    "NO": "Norwegian", "FI": "Finnish", "CS": "Czech", "SK": "Slovak", "HU": "Hungarian",
    "RO": "Romanian", "HR": "Croatian", "BG": "Bulgarian", "UK": "Ukrainian",
    "SW": "Swahili", "AF": "Afrikaans", "EN": "English",
}

def lang_full_name(lang_code):
    code = lang_code.lstrip("#").upper()
    return LANG_FULL_NAMES.get(code, code)

# ==========================================================
# GROUP POST FORMAT - customizable OTP post for the forward groups.
#   mode "default" -> the ORIGINAL format (code path unchanged, this stays the default)
#   mode "custom"  -> admin-edited text template + button layout (below)
# Edit from the bot (Admin > Settings > OTP Group > Group Post Format) or from the web console.
# ==========================================================
GROUP_FMT_VARS = [
    ("flag", "country flag (premium flag when enabled)"), ("iso", "country code, e.g. CM"),
    ("country", "country name"), ("app_icon", "service icon"), ("app", "service name"),
    ("number", "masked number"), ("number_code", "masked number inside <code>"),
    ("lang", "language name, e.g. English"), ("lang_code", "language code, e.g. EN"),
    ("otp", "the code"), ("message", "original SMS text"), ("message_hl", "original SMS with the code in bold"),
    ("service", "service name (same as {app})"), ("language", "language name (same as {lang})"), ("sms", "original SMS text (same as {message})"),
    ("sms_emoji", "SMS emoji from OTP EMOJIS"), ("lang_emoji", "language emoji from OTP EMOJIS"),
]
GROUP_FMT_BUTTONS_HELP = ("Icon of any button by ID: [channel#5368324170671202286]  [otp:Label#ID]  Label#ID :: https://link\n"
                          "One row per line, buttons in a row separated by |  \n"
                          "[otp] code copy button | [lang] language copy button | [number] link to this bot | "
                          "[channel] channel link | [custom] the group's own custom buttons\n"
                          "Rename any of them: [channel:My Channel]  [otp:Code {otp}]\n"
                          "Own link button: Label :: https://t.me/xyz")
GROUP_FMT_PRESETS = {
    "style2": {
        "label": "Style 2 (screenshot style)",
        "text": "{flag} {iso} | {app_icon} {number} | 🌐 {lang}\n<blockquote>💬 {message_hl}</blockquote>",
        "layout": "[channel:Channel] | [otp]\n[number:Get Number]",
    },
}
_GF_ALLOWED_TAGS = {"b", "i", "u", "s", "code", "pre", "a", "blockquote", "tg-emoji", "tg-spoiler", "strong", "em"}


def group_fmt_cfg():
    cfg = bot_settings.get("group_format")
    if not isinstance(cfg, dict):
        cfg = {}
    return {"mode": "custom" if cfg.get("mode") == "custom" else "default",
            "text": str(cfg.get("text") or ""), "layout": str(cfg.get("layout") or "")}


def group_fmt_sample_vars():
    return {"flag": "🇨🇲", "iso": "CM", "country": "Cameroon", "app_icon": "📘", "app": "Facebook",
            "number": "+2376••0566", "number_code": "<code>+2376••0566</code>", "lang": "English", "lang_code": "EN",
            "otp": "723005", "message": "Facebook: Your code is 723005", "message_hl": "Facebook: Your code is <b>723005</b>",
            "service": "Facebook", "language": "English", "sms": "Facebook: Your code is 723005", "sms_emoji": "💬", "lang_emoji": "🔈"}


def group_fmt_text(tpl, v):
    known = dict(v)
    def sub(m):
        k = m.group(1)
        if k not in known:
            raise KeyError(k)
        return known[k]
    return re.sub(r"\{(\w+)\}", sub, str(tpl))


def group_fmt_check_html(text):
    """Telegram-HTML sanity check: only allowed tags, all closed in order."""
    from html.parser import HTMLParser
    stack, errs = [], []
    class P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag not in _GF_ALLOWED_TAGS: errs.append(f"tag <{tag}> is not allowed")
            else: stack.append(tag)
        def handle_endtag(self, tag):
            if not stack or stack[-1] != tag: errs.append(f"</{tag}> closed in the wrong place")
            else: stack.pop()
    try:
        P().feed(text)
    except Exception as e:
        errs.append(str(e)[:80])
    if stack: errs.append(f"<{stack[-1]}> is not closed")
    return errs[0] if errs else None


# Bot-action buttons: tapping one makes the bot do exactly what the matching main-menu button / command does
# (private-chat messages only: upload broadcast and OTP receive format).
_BCX_KINDS = ("get_number", "traffic", "refer", "profile", "leaderboard", "support", "2fa", "vpn_proxy", "start")
_BCX_CMD_RE = re.compile(r"^/[A-Za-z0-9_]{1,32}$")


def bcx_text(act):
    """The message text the bot should 'receive' when someone taps an action button (None = unknown)."""
    act = str(act or "")
    if act == "start":
        return "/start"
    if _BCX_CMD_RE.match(act):
        return act
    d = MENU_BUTTON_DEFS.get(act)
    return d["text"] if d else None


def bcx_button(kind, label, url=""):
    if kind == "cmd":
        _b = {"text": label, "callback_data": f"bcx|{url}", "style": "primary"}
        _apply_explicit_icon([_b], getattr(label, "icon", None))
        return _b
    d = MENU_BUTTON_DEFS.get(kind) or {}
    icon = d.get("icon_custom_emoji_id") if _prem_icons_ok() else None
    style = d.get("style", "primary")
    if label:
        btn = {"text": label, "callback_data": f"bcx|{kind}", "style": style}
    else:
        default = MENU_BUTTON_LABELS.get(kind, "▶️ Start")
        btn = {"text": _strip_leading_symbol(default) if icon else default, "callback_data": f"bcx|{kind}", "style": style}
    if icon:
        btn["icon_custom_emoji_id"] = icon
    _apply_explicit_icon([btn], getattr(label, "icon", None))
    return btn


def menu_design_action_button(action, label=""):
    """A Menu Design inline button that runs a bot action / command when tapped (stored as plain button data)."""
    if action in _BCX_KINDS:
        lab = (label or "").strip() or MENU_BUTTON_LABELS.get(action, "▶️ Start")
        return {"text": lab[:40], "callback_data": f"bcx|{action}", "style": (MENU_BUTTON_DEFS.get(action) or {}).get("style", "primary")}
    if _BCX_CMD_RE.match(str(action)) and (label or "").strip():
        return {"text": label.strip()[:40], "callback_data": f"bcx|{action}", "style": "primary"}
    return None


def menu_design_parse_button(text):
    """'Label - [get_number]' / 'Label - /help' -> button dict, else None (caller falls back to 'Label - https://link')."""
    m = re.match(r"^(.*\S)\s+-\s*(\[(?:" + "|".join(_BCX_KINDS) + r")\]|/[A-Za-z0-9_]{1,32})\s*$", str(text or "").strip(), re.S | re.I)
    if not m:
        m = re.match(r"^(.*\S)\s*-\s*(\[(?:" + "|".join(_BCX_KINDS) + r")\]|/[A-Za-z0-9_]{1,32})\s*$", str(text or "").strip(), re.S | re.I)
    if not m:
        return None
    lab, icon = m.group(1).strip(), None
    mi = re.match(r"^(.*?)\s*#(\d{8,25})$", lab, re.S)
    if mi:
        lab, icon = mi.group(1).strip(), mi.group(2)
    btn = menu_design_action_button(m.group(2).strip("[]").lower() if m.group(2).startswith("[") else m.group(2), lab)
    if btn and icon:
        btn["icon_custom_emoji_id"] = icon
    return btn


def group_fmt_parse_layout(layout):
    """-> (rows, error). rows = [[('otp'|'lang'|'number'|'channel'|'custom'|<bot action>|'cmd'|'url', label, url), ...], ...]"""
    rows = []
    for line in str(layout or "").split("\n"):
        line = line.strip()
        if not line:
            continue
        row = []
        for part in [x.strip() for x in line.split("|")]:
            if not part:
                continue
            m = re.match(r"^\[(otp_app|otp|lang|number|channel|custom|" + "|".join(_BCX_KINDS) + r")(?:#(\d{8,25}))?(?::(.*))?\]$", part, re.I | re.S)
            if m:
                lab, icon = (m.group(3) or "").strip(), m.group(2)
                mi = re.match(r"^(.*?)\s*#(\d{8,25})$", lab, re.S)      # [otp:Label#ID]
                if mi:
                    lab, icon = mi.group(1).strip(), mi.group(2)
                row.append((m.group(1).lower(), _mk_label(lab, icon), ""))
            elif "::" in part:
                label, _, url = part.partition("::")
                label, url = label.strip(), url.strip()
                icon = None
                mi = re.match(r"^(.*?)\s*#(\d{8,25})$", label, re.S)      # Label#ID :: https://...
                if mi:
                    label, icon = mi.group(1).strip(), mi.group(2)
                if label and _BCX_CMD_RE.match(url):
                    row.append(("cmd", _mk_label(label, icon), url))
                    continue
                if not label or not re.match(r"^(https?://|tg://)\S+$", url):
                    return None, f"bad link button: {part[:40]}"
                row.append(("url", _mk_label(label, icon), url))
            else:
                return None, f"unknown button: {part[:40]}"
        if len(row) > 8:
            return None, "max 8 buttons in one row"
        if row:
            rows.append(row)
    if not rows:
        return None, "layout is empty"
    if len(rows) > 10:
        return None, "max 10 rows"
    return rows, None


def group_fmt_validate(text, layout):
    """-> error text or None."""
    if not str(text or "").strip():
        return "text template is empty"
    try:
        out = group_fmt_text(text, group_fmt_sample_vars())
    except KeyError as e:
        names = ", ".join("{" + k + "}" for k, _ in GROUP_FMT_VARS)
        return f"unknown placeholder {{{e.args[0]}}}. Allowed: {names}"
    if len(out) > 3500:
        return "text is too long"
    err = group_fmt_check_html(out)
    if err:
        return err
    _rows, err = group_fmt_parse_layout(layout)
    if not err and any(k == "otp_app" for r_ in _rows for k, _l, _u in r_):
        return "[otp_app] works only in the OTP receive (inbox) format"
    if not err:
        bad = next((k for r_ in _rows for k, _l, _u in r_ if k in _BCX_KINDS or k == "cmd"), None)
        if bad:
            return "bot-action buttons ([get_number], /command ...) work only in the upload broadcast and the OTP receive format, not in group posts"
    return err


def group_fmt_vars(display_num, masked, iso, app_full_name, prem_app_html, msg_text, otp, lang):
    esc = html.escape
    esc_msg = esc(str(msg_text or "")[:700])
    esc_otp = esc(str(otp))
    hl = esc_msg.replace(esc_otp, f"<b>{esc_otp}</b>", 1) if esc_otp and esc_otp in esc_msg else esc_msg
    try:
        country = (_country_name_from_iso(iso) or "").title()
    except Exception:
        country = ""
    return {"flag": get_flag_info_html(display_num), "iso": esc(str(iso)), "country": esc(country),
            "app_icon": prem_app_html, "app": esc(str(app_full_name)), "number": esc(str(masked)),
            "number_code": f"<code>{esc(str(masked))}</code>", "lang": esc(lang_full_name(lang)),
            "lang_code": esc(str(lang).lstrip("#").upper()), "otp": esc(str(otp)), "message": esc_msg, "message_hl": hl,
            "service": esc(str(app_full_name)), "language": esc(lang_full_name(lang)), "sms": esc_msg,
            "sms_emoji": otp_emoji_vars()["sms_emoji"], "lang_emoji": otp_emoji_vars()["lang_emoji"]}


def group_fmt_buttons(rows, otp, lang, fw, bot_username):
    ok_icons = _prem_icons_ok()
    lang_name = lang_full_name(lang)
    kb = []
    for row in rows:
        out = []
        for kind, label, url in row:
            n0, x_icon = len(out), getattr(label, "icon", None)
            lab = label.replace("{otp}", str(otp)).replace("{lang}", lang_name) if label else ""
            if kind == "otp":
                lab = lab or str(otp)
                out.append({"text": lab, "icon_custom_emoji_id": "5337302974806922068", "copy_text": {"text": str(otp)}, "style": "success"} if ok_icons
                           else {"text": f"🔢 {lab}", "copy_text": {"text": str(otp)}, "style": "success"})
            elif kind == "lang":
                lab = lab or lang_name
                out.append({"text": lab, "icon_custom_emoji_id": "5336972142066047577", "copy_text": {"text": lang_name}, "style": "success"} if ok_icons
                           else {"text": f"🌐 {lab}", "copy_text": {"text": lang_name}, "style": "primary"})
            elif kind == "number":
                lab = lab or "Get Number"
                link = f"https://t.me/{bot_username.lstrip('@')}"
                out.append({"text": lab, "icon_custom_emoji_id": "4969841369850840381", "url": link, "style": "primary"} if ok_icons
                           else {"text": f"📞 {lab}", "url": link, "style": "primary"})
            elif kind == "channel":
                lab = lab or "Channel"
                link = bot_settings.get("channel_link", "https://t.me/raj7hd")
                icon = _service_icon_id("TELEGRAM") or "5337010556253543833"
                out.append({"text": lab, "icon_custom_emoji_id": icon, "url": link, "style": "primary"} if ok_icons
                           else {"text": f"🔔 {lab}", "url": link, "style": "primary"})
            elif kind == "custom":
                for cb_ in (fw or {}).get("buttons", []):
                    b_obj = {"text": cb_["text"], "url": cb_["url"], "style": "primary"}
                    if "icon_custom_emoji_id" in cb_: b_obj["icon_custom_emoji_id"] = cb_["icon_custom_emoji_id"]
                    out.append(b_obj)
            elif kind == "url":
                out.append({"text": lab, "url": url, "style": "primary"})
            if not str(label) and not x_icon and kind in ("otp", "lang", "number", "channel"):
                _pfx = {"otp": "code", "lang": "lang", "number": "getnumber", "channel": "channel"}[kind]
                _cfg_ = parse_kv(cm_text("otp_group_btn"))
                for _b in out[n0:]:
                    _btn_cfg_override(_b, _cfg_, _pfx, {"{otp}": otp, "{lang}": lang_name})
            _apply_explicit_icon(out[n0:], x_icon)
        if out:
            kb.append(out)
    return kb


def build_group_post(display_num, masked, iso, app_full_name, prem_app_html, msg_text, otp, lang, fw, test=False):
    """Returns (html_text, inline_keyboard_rows) for one forward group. Default mode = original behaviour."""
    cfg = group_fmt_cfg()
    if cfg["mode"] == "custom" and cfg["text"]:
        try:
            rows, lerr = group_fmt_parse_layout(cfg["layout"])
            if not lerr:
                v = group_fmt_vars(display_num, masked, iso, app_full_name, prem_app_html, msg_text, otp, lang)
                text = render_body_text(group_fmt_text(cfg["text"], v))
                kb = group_fmt_buttons(rows, otp, lang, fw, BOT_USERNAME)
                if kb:
                    return text, kb
        except Exception as e:
            print(f"⚠️ Custom group format failed, using default: {str(e)[:100]}")
    # ---- original default format (unchanged) ----
    if test:
        text = render_body_text(f"{get_flag_info_html(display_num)} #{iso}  {prem_app_html}  {masked}")
    else:
        text = render_body_text(f"{get_flag_info_html(display_num)} #{iso}  {prem_app_html}  <code>{masked}</code>")
    kb = [build_otp_code_row(otp, lang)]
    kb.extend(build_otp_broadcast_kb(otp, msg_text, fw, BOT_USERNAME))
    return text, kb


def group_fmt_menu_text():
    cfg = group_fmt_cfg()
    e = html.escape
    t = (f"🎨 <b>GROUP POST FORMAT</b>\n\n<b>Active:</b> {'Custom ✏️' if cfg['mode'] == 'custom' else 'Default (original)'}\n\n"
         "The Default format never changes - switch back to it any time. Custom is yours to edit.\n")
    if cfg["text"]:
        t += f"\n<b>Custom text:</b>\n<pre>{e(cfg['text'])}</pre>\n<b>Custom buttons:</b>\n<pre>{e(cfg['layout'])}</pre>"
    else:
        t += "\n<i>No custom format saved yet - apply Style 2 or edit the text to start.</i>"
    return t


def group_fmt_menu_kb():
    cfg = group_fmt_cfg()
    ico = "icon_custom_emoji_id"
    kb = [[{"text": ("✅ " if cfg["mode"] == "default" else "") + "Use Default", ico: "5420517437885943844", "callback_data": "grpfmt_default", "style": "primary"},
           {"text": ("✅ " if cfg["mode"] == "custom" else "") + "Use Custom", ico: "5420517437885943844", "callback_data": "grpfmt_custom", "style": "primary"}]]
    for k, pr in GROUP_FMT_PRESETS.items():
        kb.append([{"text": f"🎨 Apply {pr['label']}", ico: "5420155432272438703", "callback_data": f"grpfmt_preset_{k}", "style": "success"}])
    kb.append([{"text": "✏️ Edit Text", ico: "5420323438508155202", "callback_data": "grpfmt_edit_text", "style": "primary"},
               {"text": "🔘 Edit Buttons", ico: "5420323438508155202", "callback_data": "grpfmt_edit_layout", "style": "primary"}])
    kb.append([{"text": "👁 Preview", ico: "5337132498965010628", "callback_data": "grpfmt_preview", "style": "primary"},
               {"text": "❓ Help", ico: "5192739271886282680", "callback_data": "grpfmt_help", "style": "primary"}])
    kb.append([{"text": "Back", ico: "5267490665117275176", "callback_data": "manage_otp_groups", "style": "primary"}])
    return {"inline_keyboard": kb}


# ==========================================================
# UPLOAD BROADCAST FORMAT - the message every user gets after numbers are uploaded.
#   mode "default" -> original message (unchanged) | "custom" -> your template | "off" -> no broadcast
# Edit from the bot (Admin > System > Upload Broadcast) or from the web console (System page).
# ==========================================================
UBC_VARS = [
    ("flag", "country flag"), ("country", "country name"), ("app_icon", "service icon"), ("service", "service name"),
    ("count", "how many numbers were added"), ("reward", "reward with currency, e.g. 0.15 BDT"),
    ("reward_amount", "reward number only"), ("currency", "currency name"), ("bot", "@bot username"),
    ("app", "service icon (same as {app_icon})"),
]
UBC_BUTTONS_HELP = ("Icon of any button by ID: [get_number#5368324170671202286]  Label#ID :: https://link\n"
                    "One row per line, buttons in a row separated by |  \n"
                    "BOT ACTIONS (tap = same as the bot's own button): [get_number] [traffic] [refer] [profile] [leaderboard] [support] [2fa] [vpn_proxy] [start]\n"
                    "Any bot command: Label :: /start\n"
                    "[number] link that opens this bot | [channel] channel link\n"
                    "Rename: [get_number:Get Numbers]\n"
                    "Own link: Label :: https://t.me/xyz\n"
                    "Buttons are optional - leave empty for a text-only message.")
UBC_PRESETS = {
    "starter": {
        "label": "Starter (text + Get Numbers button)",
        "text": "🔔 <b>NEW NUMBERS ADDED</b>\n{flag} {country} {app_icon} {service}\n📤 Total Added: <b>{count}</b>\n💰 Reward: <b>{reward}</b>",
        "layout": "[get_number:Get Numbers]",
    },
}


def ubc_cfg():
    cfg = bot_settings.get("upload_broadcast")
    if not isinstance(cfg, dict):
        cfg = {}
    mode = cfg.get("mode") if cfg.get("mode") in ("custom", "off") else "default"
    return {"mode": mode, "text": str(cfg.get("text") or ""), "layout": str(cfg.get("layout") or "")}


def ubc_sample_vars():
    return {"flag": "🇧🇩", "country": "Bangladesh", "app_icon": "💬", "service": "WhatsApp", "count": "250",
            "reward": "0.15 BDT", "reward_amount": "0.15", "currency": "BDT", "bot": "@yourbot", "app": "💬"}


def ubc_validate(text, layout):
    """-> error text or None."""
    if not str(text or "").strip():
        return "text template is empty"
    try:
        out = group_fmt_text(text, ubc_sample_vars())
    except KeyError as e:
        names = ", ".join("{" + k + "}" for k, _ in UBC_VARS)
        return f"unknown placeholder {{{e.args[0]}}}. Allowed: {names}"
    if len(out) > 3500:
        return "text is too long"
    err = group_fmt_check_html(out)
    if err:
        return err
    if str(layout or "").strip():
        rows, err = group_fmt_parse_layout(layout)
        if err:
            return err
        for row in rows:
            for kind, _l, _u in row:
                if kind in ("otp", "lang", "custom", "otp_app"):
                    return f"[{kind}] is not available for the upload broadcast"
    return None


def ubc_vars(service, country, nums, reward):
    esc = html.escape
    _, app_icon = get_service_info_html(service)
    cur = get_currency()
    return {"flag": get_flag_info_html(nums[0]) if nums else f"{PEM['world']} ", "country": esc(str(country)),
            "app_icon": app_icon, "service": esc(str(service)), "count": str(len(nums)), "reward": esc(f"{reward} {cur}"),
            "reward_amount": esc(str(reward)), "currency": esc(str(cur)), "bot": "@" + str(BOT_USERNAME).lstrip("@"), "app": app_icon}


def ubc_buttons(layout):
    if not str(layout or "").strip():
        return None
    rows, err = group_fmt_parse_layout(layout)
    if err:
        return None
    kb = []
    link = f"https://t.me/{str(BOT_USERNAME).lstrip('@')}"
    for row in rows:
        out = []
        for kind, label, url in row:
            n0, x_icon = len(out), getattr(label, "icon", None)
            if kind == "number":
                out.append({"text": label or "Get Numbers", "url": link, "style": "primary"})
            elif kind == "channel":
                out.append({"text": label or "Channel", "url": bot_settings.get("channel_link", "https://t.me/raj7hd"), "style": "primary"})
            elif kind == "url":
                out.append({"text": label, "url": url, "style": "primary"})
            elif kind in _BCX_KINDS or kind == "cmd":
                out.append(bcx_button(kind, label, url))
            _apply_explicit_icon(out[n0:], x_icon)
        if out:
            kb.append(out)
    return kb or None


def ubc_default_text(service, country, nums, reward):
    """The original upload broadcast message (used for previews; the upload code paths keep their own copy)."""
    _, prem_app_html = get_service_info_html(service)
    prem_flag_html = get_flag_info_html(nums[0]) if nums else f"{PEM['world']} "
    return render_body_text(f"➖➖➖➖➖➖➖➖\n《 NEW NUMBERS 》\n➖➖➖➖➖➖➖➖\n{prem_flag_html} {country} {prem_app_html} {service}\n➖➖➖➖➖➖➖➖\n"
                            f"📤 Total Added: <b>{len(nums)}</b>\n{PEM['money']} Reward: <b>{reward} {get_currency()}</b>\n➖➖➖➖➖➖➖➖\nUse /start to get your numbers!")


def ubc_custom(service, country, nums, reward):
    """(text, keyboard_rows|None) when Custom mode is active and valid, else None (caller keeps the default)."""
    cfg = ubc_cfg()
    if cfg["mode"] != "custom" or not cfg["text"]:
        return None
    try:
        txt = render_body_text(group_fmt_text(cfg["text"], ubc_vars(service, country, nums, reward)))
        return txt, ubc_buttons(cfg["layout"])
    except Exception as e:
        print(f"⚠️ Custom upload broadcast failed, using default: {str(e)[:100]}")
        return None


def ubc_menu_text():
    cfg = ubc_cfg()
    e = html.escape
    mode_txt = {"default": "Default (original)", "custom": "Custom ✏️", "off": "OFF (no broadcast)"}[cfg["mode"]]
    t = (f"📣 <b>UPLOAD BROADCAST</b>\n\n<b>Active:</b> {mode_txt}\n\n"
         "This is the message every user gets after numbers are uploaded. Default never changes - switch back any time.\n")
    if cfg["text"]:
        t += f"\n<b>Custom text:</b>\n<pre>{e(cfg['text'])}</pre>\n<b>Custom buttons:</b>\n<pre>{e(cfg['layout'] or '(none)')}</pre>"
    else:
        t += "\n<i>No custom message saved yet - apply the Starter or edit the text to begin.</i>"
    return t


def ubc_menu_kb():
    cfg = ubc_cfg()
    ico = "icon_custom_emoji_id"
    mk = lambda m: "✅ " if cfg["mode"] == m else ""
    kb = [[{"text": mk("default") + "Default", ico: "5420517437885943844", "callback_data": "ubc_default", "style": "primary"},
           {"text": mk("custom") + "Custom", ico: "5420517437885943844", "callback_data": "ubc_custom", "style": "primary"},
           {"text": mk("off") + "OFF", ico: "5420517437885943844", "callback_data": "ubc_off", "style": "danger"}]]
    for k, pr in UBC_PRESETS.items():
        kb.append([{"text": f"🎨 Apply {pr['label']}", ico: "5420155432272438703", "callback_data": f"ubc_preset_{k}", "style": "success"}])
    kb.append([{"text": "✏️ Edit Text", ico: "5420323438508155202", "callback_data": "ubc_edit_text", "style": "primary"},
               {"text": "🔘 Edit Buttons", ico: "5420323438508155202", "callback_data": "ubc_edit_layout", "style": "primary"}])
    kb.append([{"text": "👁 Preview", ico: "5337132498965010628", "callback_data": "ubc_preview", "style": "primary"},
               {"text": "❓ Help", ico: "5192739271886282680", "callback_data": "ubc_help", "style": "primary"}])
    kb.append([{"text": "Back", ico: "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
    return {"inline_keyboard": kb}


# ==========================================================
# OTP RECEIVE (INBOX) FORMAT - what the OWNER of a number gets in his own chat when an OTP arrives.
#   mode "default" -> the original message + copy button (still editable via Menu Design > Edit OTP Notify)
#   mode "custom"  -> template text + button layout below (e.g. the Style 2 preset)
# ==========================================================
IBX_VARS = [
    ("flag", "country flag"), ("iso", "country code"), ("country", "country name"), ("app_icon", "service icon"),
    ("service", "service name"), ("phone", "the number"), ("reward", "reward amount (number only)"),
    ("currency", "currency name, e.g. USDT"), ("currency_symbol", "currency symbol, e.g. $"),
    ("otp", "the code"), ("message", "original SMS text"), ("message_hl", "SMS with the code in bold"),
    ("lang", "language name"),
    ("phone_emoji", "phone emoji from OTP EMOJIS"), ("reward_emoji", "reward emoji from OTP EMOJIS"),
    ("phone_plain", "phone number WITHOUT tap-to-copy ({phone} copies on one tap)"),
]
IBX_BUTTONS_HELP = ("Icon of any button by ID: [otp#5368324170671202286]  [otp_app#ID]  Label#ID :: https://link\n"
                    "One row per line, buttons in a row separated by |  \n"
                    "[otp] code copy button (original look) | [otp_app] green copy button with the service icon\n"
                    "BOT ACTIONS (tap = same as the bot's own button): [get_number] [traffic] [refer] [profile] [leaderboard] [support] [2fa] [vpn_proxy] [start]\n"
                    "Any bot command: Label :: /start\n"
                    "[number] link to this bot | [channel] channel link\n"
                    "Rename: [otp_app:📋 {otp}]  [number:Get Number]\n"
                    "Own link: Label :: https://t.me/xyz")
IBX_PRESETS = {
    "style2": {
        "label": "Style 2 (screenshot style)",
        "text": "📞 {phone}\n💰 +{reward}{currency_symbol}",
        "layout": "[otp_app]",
    },
}
_CURRENCY_SYMBOLS = {"USDT": "$", "USD": "$", "BDT": "৳", "INR": "₹", "PKR": "₨", "EUR": "€", "GBP": "£", "TRX": "TRX"}


def ibx_cfg():
    cfg = bot_settings.get("inbox_format")
    if not isinstance(cfg, dict):
        cfg = {}
    return {"mode": "custom" if cfg.get("mode") == "custom" else "default",
            "text": str(cfg.get("text") or ""), "layout": str(cfg.get("layout") or "")}


def ibx_sample_vars():
    return {"flag": "🇨🇲", "iso": "CM", "country": "Cameroon", "app_icon": "📘", "service": "Facebook", "phone": "<code>+237625541568</code>", "phone_plain": "+237625541568",
            "reward": "0.0011", "currency": "USDT", "currency_symbol": "$", "otp": "96994",
            "message": "Facebook: Your code is 96994", "message_hl": "Facebook: Your code is <b>96994</b>", "lang": "English",
            "phone_emoji": "📞", "reward_emoji": "🪙"}


def _ibx_tpl(tpl):
    return re.sub(r"(<code>\s*)\{phone\}(\s*</code>)", r"\1{phone_plain}\2", tpl)


def ibx_validate(text, layout):
    """-> error text or None. Empty layout = the original single copy button."""
    if not str(text or "").strip():
        return "text template is empty"
    try:
        out = group_fmt_text(_ibx_tpl(text), ibx_sample_vars())
    except KeyError as e:
        names = ", ".join("{" + k + "}" for k, _ in IBX_VARS)
        return f"unknown placeholder {{{e.args[0]}}}. Allowed: {names}"
    if len(out) > 3500:
        return "text is too long"
    err = group_fmt_check_html(out)
    if err:
        return err
    if str(layout or "").strip():
        rows, err = group_fmt_parse_layout(layout)
        if err:
            return err
        for row in rows:
            for kind, _l, _u in row:
                if kind in ("lang", "custom"):
                    return f"[{kind}] is not available in the OTP receive format"
    return None


def ibx_vars(service, iso, phone, reward, otp, msg_text, lang, app_icon_html):
    esc = html.escape
    esc_msg = esc(str(msg_text or "")[:700])
    esc_otp = esc(str(otp))
    hl = esc_msg.replace(esc_otp, f"<b>{esc_otp}</b>", 1) if esc_otp and esc_otp in esc_msg else esc_msg
    cur = str(get_currency())
    return {"flag": get_flag_info_html(phone), "iso": esc(str(iso)), "country": esc(_country_name_from_iso(iso) or str(iso or "Unknown")),
            "app_icon": app_icon_html, "service": esc(str(service)), "phone": f"<code>{esc(str(phone))}</code>", "phone_plain": esc(str(phone)), "reward": esc(str(reward)),
            "currency": esc(cur), "currency_symbol": esc(_CURRENCY_SYMBOLS.get(cur.upper(), cur)), "otp": esc(str(otp)),
            "message": esc_msg, "message_hl": hl, "lang": esc(lang_full_name(lang)),
            "phone_emoji": otp_emoji_vars()["phone_emoji"], "reward_emoji": otp_emoji_vars()["reward_emoji"]}


def ibx_buttons(layout, service, app_icon_html, otp):
    if not str(layout or "").strip():
        return [[{"text": f"{otp}", "icon_custom_emoji_id": "5353022963132174959", "copy_text": {"text": otp}}]]
    rows, err = group_fmt_parse_layout(layout)
    if err:
        return None
    link = f"https://t.me/{str(BOT_USERNAME).lstrip('@')}"
    kb = []
    for row in rows:
        out = []
        for kind, label, url in row:
            n0, x_icon = len(out), getattr(label, "icon", None)
            lab = label.replace("{otp}", str(otp)) if label else ""
            if kind == "otp":
                out.append({"text": lab or f"{otp}", "icon_custom_emoji_id": "5353022963132174959", "copy_text": {"text": otp}})
            elif kind == "otp_app":
                lab = lab or f"📋 {otp}"
                sid = _service_icon_id(service) if _prem_icons_ok() else None
                if sid:
                    out.append({"text": lab, "icon_custom_emoji_id": sid, "copy_text": {"text": otp}, "style": "success"})
                else:
                    plain = re.sub(r"<[^>]+>", "", str(app_icon_html or "")).strip()
                    out.append({"text": f"{plain} {lab}".strip(), "copy_text": {"text": otp}, "style": "success"})
            elif kind == "number":
                out.append({"text": lab or "Get Number", "url": link, "style": "primary"})
            elif kind == "channel":
                out.append({"text": lab or "Channel", "url": bot_settings.get("channel_link", "https://t.me/raj7hd"), "style": "primary"})
            elif kind == "url":
                out.append({"text": label, "url": url, "style": "primary"})
            elif kind in _BCX_KINDS or kind == "cmd":
                out.append(bcx_button(kind, label, url))
            if not str(label) and not x_icon and kind in ("otp", "otp_app"):
                for _b in out[n0:]:
                    _btn_cfg_override(_b, parse_kv(cm_text("otp_notify_btn")), "code", {"{otp}": otp})
            _apply_explicit_icon(out[n0:], x_icon)
        if out:
            kb.append(out)
    return kb or None


def build_otp_inbox_post(service, iso, phone, reward, otp, msg_text, lang, app_icon_html):
    """(text, keyboard_rows) for the owner's inbox. Default mode = original behaviour, byte for byte."""
    cfg = ibx_cfg()
    if cfg["mode"] == "custom" and cfg["text"]:
        try:
            kb = ibx_buttons(cfg["layout"], service, app_icon_html, otp)
            if kb:
                v = ibx_vars(service, iso, phone, reward, otp, msg_text, lang, app_icon_html)
                return render_body_text(group_fmt_text(_ibx_tpl(cfg["text"]), v)), kb
        except Exception as e:
            print(f"⚠️ Custom OTP receive format failed, using default: {str(e)[:100]}")
    _nbtn = _btn_cfg_override({"text": f"{otp}", "icon_custom_emoji_id": "5353022963132174959", "copy_text": {"text": otp}},
                              parse_kv(cm_text("otp_notify_btn")), "code", {"{otp}": otp})
    return (build_otp_notify_msg(service, iso, phone, reward), [[_nbtn]])


def ibx_menu_text():
    cfg = ibx_cfg()
    e = html.escape
    t = (f"📥 <b>OTP RECEIVE FORMAT</b>\n\n<b>Active:</b> {'Custom ✏️' if cfg['mode'] == 'custom' else 'Default (original)'}\n\n"
         "This is the message a user gets in his own chat when an OTP arrives on his number. "
         "Default never changes (its text can still be edited in Menu Design → Edit OTP Notify) - switch back any time.\n")
    if cfg["text"]:
        t += f"\n<b>Custom text:</b>\n<pre>{e(cfg['text'])}</pre>\n<b>Custom buttons:</b>\n<pre>{e(cfg['layout'] or '(original copy button)')}</pre>"
    else:
        t += "\n<i>No custom format saved yet - apply Style 2 or edit the text to start.</i>"
    return t


def ibx_menu_kb():
    cfg = ibx_cfg()
    ico = "icon_custom_emoji_id"
    kb = [[{"text": ("✅ " if cfg["mode"] == "default" else "") + "Use Default", ico: "5420517437885943844", "callback_data": "ibx_default", "style": "primary"},
           {"text": ("✅ " if cfg["mode"] == "custom" else "") + "Use Custom", ico: "5420517437885943844", "callback_data": "ibx_custom", "style": "primary"}]]
    for k, pr in IBX_PRESETS.items():
        kb.append([{"text": f"🎨 Apply {pr['label']}", ico: "5420155432272438703", "callback_data": f"ibx_preset_{k}", "style": "success"}])
    kb.append([{"text": "✏️ Edit Text", ico: "5420323438508155202", "callback_data": "ibx_edit_text", "style": "primary"},
               {"text": "🔘 Edit Buttons", ico: "5420323438508155202", "callback_data": "ibx_edit_layout", "style": "primary"}])
    kb.append([{"text": "👁 Preview", ico: "5337132498965010628", "callback_data": "ibx_preview", "style": "primary"},
               {"text": "❓ Help", ico: "5192739271886282680", "callback_data": "ibx_help", "style": "primary"}])
    kb.append([{"text": "Back", ico: "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
    return {"inline_keyboard": kb}


def txt_emoji_menu():
    ov = bot_settings.get("custom_body_emojis", {}) or {}
    txt = ("━━━━━━━━━━━━━━━\n《 🔤 <b>TEXT EMOJIS</b> 》\n━━━━━━━━━━━━━━━\n"
           "Choose which premium emoji replaces a normal emoji inside the bot's messages (for example the ⏳ in <i>Waiting for OTP</i>).\n\n"
           f"Your overrides: <b>{len(ov)}</b> · built-in: <b>{len(GLOBAL_BODY_EMOJIS)}</b>\n\n"
           "💡 In <b>any</b> template or message text you can also write a premium emoji by its ID: <code>{e:ID}</code> (ID = the premium emoji number)")
    kb = []
    for ch, eid in sorted(ov.items()):
        row = {"text": f"{ch} → {eid if eid else 'plain (no premium)'}", "callback_data": "dummy_alert", "style": "primary"}
        if eid: row["icon_custom_emoji_id"] = eid
        kb.append([row, {"text": "🗑", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"txt_emoji_del|||{ch}", "style": "danger"}])
    kb.append([{"text": "➕ Set / Change one", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "txt_emoji_add", "style": "success"}])
    kb.append([{"text": "📋 Show built-in list", "icon_custom_emoji_id": "5352862640592949843", "callback_data": "txt_emoji_defaults", "style": "primary"},
               {"text": "♻️ Reset all", "icon_custom_emoji_id": "5420155432272438703", "callback_data": "txt_emoji_reset", "style": "danger"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
    return render_body_text(txt), {"inline_keyboard": kb}


def build_otp_broadcast_kb(otp, msg_text, fw, bot_username):
    """OTP গ্রুপ broadcast এর জন্য পরিষ্কার, readable keyboard বানায়।"""
    kb = []
    _ok_icons = _prem_icons_ok()
    top_row = [({"text": "NUMBER", "icon_custom_emoji_id": "4969841369850840381", "url": f"https://t.me/{bot_username.lstrip('@')}", "style": "primary"} if _ok_icons
                else {"text": "📱 NUMBER", "url": f"https://t.me/{bot_username.lstrip('@')}", "style": "primary"})]
    custom_btns = fw.get("buttons", [])
    if custom_btns:
        first = custom_btns[0]
        b_obj = {"text": first["text"], "url": first["url"], "style": "primary"}
        if "icon_custom_emoji_id" in first: b_obj["icon_custom_emoji_id"] = first["icon_custom_emoji_id"]
        top_row.append(b_obj)
    else:
        _tg_icon = _service_icon_id("TELEGRAM") or "5337010556253543833"
        if _ok_icons:
            top_row.append({"text": "CHANNEL", "icon_custom_emoji_id": _tg_icon, "url": bot_settings.get("channel_link", "https://t.me/raj7hd"), "style": "primary"})
        else:
            top_row.append({"text": "📢 CHANNEL", "url": bot_settings.get("channel_link", "https://t.me/raj7hd"), "style": "primary"})
    _gcfg = parse_kv(cm_text("otp_group_btn"))
    top_row[0] = _btn_cfg_override(top_row[0], _gcfg, "getnumber")
    if not custom_btns:
        top_row[1] = _btn_cfg_override(top_row[1], _gcfg, "channel")
    kb.append(top_row)
    for btn in custom_btns[1:]:
        b_obj = {"text": btn["text"], "url": btn["url"], "style": "primary"}
        if "icon_custom_emoji_id" in btn: b_obj["icon_custom_emoji_id"] = btn["icon_custom_emoji_id"]
        kb.append([b_obj])
    return kb

def _norm_key(s):
    """service/country নাম মেলানোর জন্য normalize করে — অতিরিক্ত স্পেস ও case পার্থক্য উপেক্ষা করে।"""
    return re.sub(r'\s+', ' ', str(s).strip().upper())


def _parse_chat_identifier(raw):
    """📢 OTP Group/Channel যোগ করার সময় admin chat ID, @username, অথবা t.me লিংক — যেকোনো ফরম্যাটে দিলেই ঠিক chat_id বের করে দেয়।"""
    t = str(raw).strip()
    if not t:
        return None
    # t.me/xxx বা https://t.me/xxx বা telegram.me/xxx লিংক থেকে username বের করা
    m = re.search(r'(?:https?://)?(?:t(?:elegram)?\.me|telegram\.dog)/(?:joinchat/|\+)?([A-Za-z0-9_]{4,})', t)
    if m and not t.lstrip('-').isdigit():
        return f"@{m.group(1)}"
    # numeric chat id (গ্রুপ/সুপারগ্রুপের জন্য -100... বা সাধারণ সংখ্যা)
    if t.lstrip('-').isdigit():
        return t
    # @username অথবা প্লেইন username
    t = t.lstrip('@')
    return f"@{t}"


def _fuzzy_fix_country_rewards():
    """🔧 সেভ করা Country Reward key গুলোর দেশের নামে বানান ভুল (যেমন 'MUZAMBIQE') থাকলে আসল দেশের নামের (premium_flags থেকে) সাথে fuzzy-match করে ঠিক করে দেয়। রিটার্ন করে কী কী ঠিক হলো তার লিস্ট।"""
    rewards = bot_settings.get("service_country_rewards", {})
    flags_db = bot_settings.get("premium_flags", {})
    real_names_norm = {}
    for d in flags_db.values():
        nm = d.get("name", "").strip()
        if nm:
            real_names_norm[_norm_key(nm)] = nm

    fixed = []
    new_rewards = {}
    for key, val in rewards.items():
        if "|" not in key:
            new_rewards[key] = val
            continue
        svc, cnt = key.split("|", 1)
        if cnt in real_names_norm:
            new_rewards[key] = val
            continue
        matches = difflib.get_close_matches(cnt, list(real_names_norm.keys()), n=1, cutoff=0.72)
        if matches:
            correct_cnt = matches[0]
            new_key = f"{svc}|{correct_cnt}"
            if new_key not in new_rewards and new_key not in rewards:
                new_rewards[new_key] = val
                fixed.append((key, new_key, real_names_norm[correct_cnt]))
            else:
                new_rewards[key] = val  # আগে থেকেই সঠিক key আছে — conflict এড়াতে পুরনোটা বাদ দিলাম না
        else:
            new_rewards[key] = val
    bot_settings["service_country_rewards"] = new_rewards
    return fixed

def get_stock_groups(only_service=None):
    """
    🌟 একমাত্র সোর্স-অফ-ট্রুথ ফাংশন — 'Stock Count' আর 'Unused Stock' দুই জায়গাতেই
    এই একই ফাংশন থেকে ডাটা আসে, তাই সংখ্যা কখনো আলাদা হবে না।
    রিটার্ন করে: {(service_norm, country_norm): {"display": "Service - Country", "nums": [available_number_strings]}}
    এখানে "available" মানে: এখনো used_numbers_list এ যায়নি (num_share সীমা পার হয়নি)।
    """
    groups = {}
    _used = set(used_numbers_list)          # a list lookup per number was O(n^2) on big stocks
    for b in number_batches.values():
        s_n = _norm_key(b["service"])
        if only_service and s_n != _norm_key(only_service):
            continue
        c_n = _norm_key(b["country"])
        key = (s_n, c_n)
        if key not in groups:
            groups[key] = {"display": f"{b['service'].strip()} - {b['country'].strip()}", "display_country": b["country"].strip(), "nums": []}
        for n_obj in b["numbers"]:
            # a number nobody has taken yet (shares 0, no used_by) is ALWAYS available - even if an OLD record of the same number is still in
            # used_numbers_list (re-uploaded numbers used to stay "used" forever and the whole service/country vanished)
            if n_obj["num"] not in _used or (not n_obj.get("shares") and not n_obj.get("used_by")):
                groups[key]["nums"].append(n_obj["num"])
    return groups


def local_services_with_stock():
    """Services of the uploaded stock that still have at least one UNUSED number (what a user should be offered)."""
    _used = set(used_numbers_list)
    out = set()
    for b in number_batches.values():
        if b["service"] in out:
            continue
        if any((n["num"] not in _used) or (not n.get("shares") and not n.get("used_by")) for n in b["numbers"]):
            out.add(b["service"])
    return out

@_cm_board("top_users")
def build_top_users_lb(requesting_uid):
    """🏆 Top 5 leaderboard + অনুরোধকারী ইউজারের নিজের র‍্যাংক (top 5 এর বাইরে থাকলেও)।"""
    sorted_users = sorted(local_users_db.items(), key=lambda x: x[1].get("total_otps", 0), reverse=True)
    otp_reward = bot_settings.get("otp_reward", 0)
    medals = ["🥇", "🥈", "🥉", "🏅", "🎖"]

    txt = "━━━━━━━━━━━━━━━\n🏆 <b>TOP 5 USERS LEADERBOARD</b>\n━━━━━━━━━━━━━━━\n\n"
    req_key = str(requesting_uid)
    my_rank = None

    for i, (uid, d) in enumerate(sorted_users, 1):
        if uid == req_key:
            my_rank = i
        if i <= 5:
            otps = d.get("total_otps", 0)
            earned = round(otps * otp_reward, 2)
            txt += f"{medals[i-1]} {lb_user_label(uid, requesting_uid)}\n   └ {otps} OTP | {earned} {get_currency()}\n\n"

    if not sorted_users:
        txt += "<i>এখনো কোনো ডাটা নেই।</i>\n\n"

    txt += "━━━━━━━━━━━━━━━\n"
    my_data = local_users_db.get(req_key, {})
    my_otps = my_data.get("total_otps", 0)
    my_earned = round(my_otps * otp_reward, 2)
    if my_rank:
        txt += f"📍 <b>Your Position:</b> #{my_rank} — {my_otps} OTP | {my_earned} {get_currency()}\n"
    else:
        txt += f"📍 <b>Your Position:</b> এখনো কোনো OTP নেই — {my_otps} OTP | {my_earned} {get_currency()}\n"

    return render_body_text(txt)

@_cm_board("leaderboard")
def build_leaderboard_ui(view="today", requesting_uid=None):
    """🏆 TODAY'S/WEEKLY/ALL TIME LEADERBOARD — Top 10 + নিজের position।"""
    field_map = {
        "today": ("today_otps", "TODAY'S"),
        "weekly": ("week_otps", "WEEKLY"),
        "alltime": ("total_otps", "ALL TIME"),
    }
    field, label = field_map.get(view, field_map["today"])

    today_str = datetime.now().strftime("%Y-%m-%d")
    week_str = _get_iso_week_key()

    def get_val(d):
        if view == "today":
            return d.get("today_otps", 0) if d.get("today_date") == today_str else 0
        elif view == "weekly":
            return d.get("week_otps", 0) if d.get("week_key") == week_str else 0
        return d.get("total_otps", 0)

    all_sorted = sorted(local_users_db.items(), key=lambda x: get_val(x[1]), reverse=True)
    all_sorted = [(uid, d) for uid, d in all_sorted if get_val(d) > 0]
    top10 = all_sorted[:10]

    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]

    if view == "today":
        subtitle = f"📅 <i>{datetime.now().strftime('%A, %d %b %Y')} — Top OTP earners</i>"
    elif view == "weekly":
        subtitle = f"📅 <i>{get_current_week_range_str()}</i>"
    else:
        subtitle = "<i>The greatest OTP earners of all time</i>"

    txt = (
        f"🏅 <b>{label} LEADERBOARD</b> 🎖\n"
        f"{subtitle}\n"
        "━━━━━━━━━━━━━━━\n"
    )
    if not top10:
        txt += "<i>এখনো কোনো ডাটা নেই।</i>\n"
    else:
        for i, (uid, d) in enumerate(top10):
            val = get_val(d)
            txt += f"{medals[i]} {lb_user_label(uid, requesting_uid)} — {val} OTPs\n"

    if requesting_uid is not None:
        req_key = str(requesting_uid)
        my_rank = None
        for i, (uid, d) in enumerate(all_sorted, 1):
            if uid == req_key:
                my_rank = i
                break
        my_val = get_val(local_users_db.get(req_key, {}))
        txt += "━━━━━━━━━━━━━━━\n"
        if my_rank:
            txt += f"📍 <b>Your Position:</b> #{my_rank} — {my_val} OTPs\n"
        else:
            txt += f"📍 <b>Your Position:</b> এখনো কোনো OTP নেই — {my_val} OTPs\n"

    return render_body_text(txt)

def mask_secret(secret):
    """🔒 API key/secret কখনো পুরোপুরি না দেখিয়ে মাঝেরটুকু **** করে দেয় — Telegram মেসেজ, লগ, error output সব জায়গায় ব্যবহারের জন্য।"""
    s = str(secret or "").strip()
    if len(s) <= 8:
        return "****" if s else "None"
    return s[:4] + "****" + s[-4:]


def mask_number(num, user_id=None):
    clean = num.replace("+", "").replace(" ", "")
    if len(clean) > 7:
        return f"{clean[:4]}XXX{clean[-3:]}"
    elif len(clean) > 2:
        return f"{clean[:1]}XXX{clean[-1:]}"
    return clean

# ==========================================
# 🌟 ADVANCED SERVICE & LANGUAGE DETECTION
# ==========================================

SERVICE_SMS_KEYWORDS = {
    # 🟢 Social Media & Chat (Added Arabic Keywords)
    "whatsapp": ["whatsapp", "wa", "wap", "w/a", "whatsapp business", "wa.me", "wa code", "wh", "واتساب", "واتساپ", "واٹس ایپ", "व्हाट्सएप", "वाट्सएप", "वॉट्सऐप", "व्हाट्सप्प", "হোয়াটসঅ্যাপ", "হোটসঅ্যাপ", "ватсап", "уотсап", "вотсап", "ватс апп", "వాట్సాప్", "വാട്‌സ്ആപ്പ്", "வாட்ஸ்அப்", "ವಾಟ್ಸಾಪ್", "વોટ્સએપ", "ਵਟਸਐਪ", "ହ୍ଵାଟସ୍ ଆପ୍", "වට්ස්ඇප්", "วอตส์แอปป์", "วอทส์แอพ", "ဝက်စ်အက်ပ်", "វ៉តសាប់", "ວອດແອັບ", "ワッツアップ", "왓츠앱", "whatsapp的", "whatsapp验证码", "וואטסאפ", "γουάτσαπ", "ዋትስአፕ", "ვოთსאფი", "վոթսափ"],
    "facebook": ["facebook", "fb", "meta", "fbook", "fb code", "facebook code", "فيسبوك", "فيس بوك"],
    "instagram": ["instagram", "insta", "ig", "ig code", "instagram code", "انستغرام", "انستقرام"],
    "telegram": ["telegram", "tg", "tele", "telegram code", "tg code", "t.me", "تيليجرام", "تليجرام"],
    "tiktok": ["tiktok", "tik tok", "tikvideo", "tiktok code", "tik code", "تيك توك"],
    "snapchat": ["snapchat", "snap", "snap code", "سناب شات"],
    "twitter": ["twitter", "x.com", "x code", "twitter code", "تويتر"],
    "discord": ["discord", "discord code", "ديسكورد"],
    "viber": ["viber", "viber code", "فايبر"],
    "line": ["line", "line code", "line verification", "لاين"],
    "wechat": ["wechat", "we chat", "wechat code", "وي تشات"],
    "signal": ["signal", "signal code", "سيجنال"],
    "linkedin": ["linkedin", "linked in", "لينكد إن"],
    "imo": ["imo", "imo code", "imo verification", "ايمو"],
    "kakaotalk": ["kakao", "kakaotalk", "كاكاو"],
    "qq": ["qq", "tencent qq"],
    "vk": ["vk", "vkontakte"],

    # 🔵 Tech & Mail
    "google": ["google", "gmail", "youtube", "g-", "google voice", "جوجل", "غوغل"],
    "microsoft": ["microsoft", "ms", "outlook", "live.com", "hotmail"],
    "apple": ["apple", "icloud", "itunes", "apple id"],
    "yahoo": ["yahoo", "yahoo code", "ymail"],
    "protonmail": ["proton", "protonmail"],
    
    # 💰 Crypto & Trading
    "binance": ["binance", "bnb", "binances"],
    "coinbase": ["coinbase"],
    "okx": ["okx", "okex"],
    "kucoin": ["kucoin"],
    "bybit": ["bybit"],
    "huobi": ["huobi", "htx"],
    "mexc": ["mexc"],
    "trustwallet": ["trust wallet", "trustwallet"],

    # 💳 Finance & Wallets
    "paytm": ["paytm", "paytm code", "paytm otp"],
    "phonepe": ["phonepe", "phone pe", "phonepe code"],
    "gpay": ["gpay", "google pay", "googlepay"],
    "upi": ["upi", "upi code", "upi otp"],
    "paypal": ["paypal", "pay pal"],
    "cashapp": ["cash app", "cashapp"],
    "wise": ["wise", "transferwise"],

    # 🛒 E-commerce & Delivery
    "amazon": ["amazon", "amzn", "amazon code"],
    "ebay": ["ebay"],
    "aliexpress": ["aliexpress", "ali express"],
    "alibaba": ["alibaba"],
    "daraz": ["daraz", "daraz code"],
    "foodpanda": ["foodpanda", "food panda"],
    "uber": ["uber", "uber code", "uber verification", "uber eats"],
    "pathao": ["pathao", "pathao ride"],

    # 🎮 Gaming & Entertainment
    "netflix": ["netflix", "netflix code"],
    "spotify": ["spotify", "spotify code"],
    "steam": ["steam", "steam guard"],
    "epicgames": ["epic games", "epicgames"],
    "roblox": ["roblox", "roblox code"],
    "riotgames": ["riot", "riot games", "valorant", "league of legends"],
    "garena": ["garena", "free fire", "freefire"],
    "playstation": ["playstation", "psn"],

    # 🎲 Betting & Casino
    "1xbet": ["1xbet", "1x bet"],
    "melbet": ["melbet", "melbet code"],
    "linebet": ["linebet"],
    "bet365": ["bet365"],
    "megapari": ["megapari"],

    # ❤️ Dating
    "tinder": ["tinder", "tinder code"],
    "bumble": ["bumble"],
    "badoo": ["badoo"]
}

def detect_service(text):
    text_lower = str(text).lower()
    for service_key, keywords in SERVICE_SMS_KEYWORDS.items():
        for kw in keywords:
            if kw in text_lower:
                return service_key.upper()
    return None

def get_service_info_html(service_text, msg_text=""):
    """Premium Emoji mode OFF -> সাধারণ (plain) app emoji; ON -> upload করা premium app emoji (<tg-emoji>)।"""
    s = str(service_text).upper().strip()
    m = str(msg_text).lower().strip()
    apps = bot_settings.get("premium_apps", {})
    
    detected_service = s
    if m:
        for service_key, keywords in SERVICE_SMS_KEYWORDS.items():
            for kw in keywords:
                if kw in m:
                    detected_service = service_key.upper()
                    break
            if detected_service != s: break

    clean_s = re.sub(r'[^\w\s]', '', detected_service).strip()
    
    for app_name, data in apps.items():
        if app_name == detected_service or app_name == clean_s or app_name in detected_service or detected_service in app_name:
            full_name = data.get("name", app_name.title())
            char = data.get("char", "📱")
            if _prem_icons_ok() and data.get("id"):
                return full_name, _tg_emoji(char, data["id"])
            return full_name, char
            
    if len(detected_service) > 20:
        return "Message", "💬"
        
    return detected_service.title(), "📱"

def _prem_icons_ok():
    """Premium ON এবং Telegram সত্যিই premium গ্রহণ করছে (verified) — তখনই বাটনে শুধু premium icon (টেক্সটে সাধারণ emoji ছাড়া) দেখানো হয়।"""
    return premium_emoji_active() and bot_settings.get("premium_verified") is True

def build_assigned_text(service, country, first_num):
    """📱 নাম্বার দেওয়ার মেসেজের হেডার — '🇸🇩 [FB] Sudan Number Assigned:' এবং নিচে 'Waiting for OTP...' বক্স।"""
    _, app_html = get_service_info_html(service)
    flag_html = get_flag_info_html(first_num) if first_num else "🌍"
    c_txt = html.escape(str(country).strip().title()) if country else ""
    original = (f"{flag_html} {app_html} <b>{c_txt} Number Assigned:</b>\n\n"
                f"┌───────────────┐\n│ ⏳ Waiting for OTP...\n└───────────────┘")
    try:        # Menu Design -> NUMBER HEADER (the default template renders exactly the original text)
        iso = ""
        if first_num:
            try:
                _, iso = get_flag_and_code(first_num)
            except Exception:
                iso = ""
        iso = iso if iso and iso != "XX" else ""
        v = {"flag": flag_html, "app_icon": app_html, "service": html.escape(str(service)), "country": c_txt, "country_upper": c_txt.upper(),
             "iso": html.escape(iso), "iso_part": f" ({html.escape(iso)})" if iso else "", "country_label": "Country:", "waiting_text": "Waiting for OTP"}
        return render_body_text(group_fmt_text(cm_text("number_header"), v))
    except Exception as e:
        print(f"⚠️ number_header template failed, using default: {str(e)[:100]}")
        return render_body_text(original)

def _service_icon_id(service):
    """সার্ভিসের premium icon ID (upload করা থাকলে), না থাকলে None।"""
    s_up = str(service).upper()
    for app_key, d in bot_settings.get("premium_apps", {}).items():
        if s_up == app_key or s_up in app_key or app_key in s_up:
            return d.get("id") or None
    return None

def build_otp_code_row(otp, lang):
    """OTP গ্রুপ মেসেজের প্রথম সারি — OTP কোড + ভাষা। Premium ON হলে দুটোই সবুজ + premium icon, OFF হলে আগের মতো সাধারণ emoji।"""
    lang_name = lang_full_name(lang)
    if _prem_icons_ok():
        row = [
            {"text": f"{otp}", "icon_custom_emoji_id": "5337302974806922068", "copy_text": {"text": otp}, "style": "success"},
            {"text": f"{lang_name}", "icon_custom_emoji_id": "5336972142066047577", "copy_text": {"text": lang_name}, "style": "success"},
        ]
    else:
        row = [
            {"text": f"🔢 {otp}", "copy_text": {"text": otp}, "style": "success"},
            {"text": f"🌐 {lang_name}", "copy_text": {"text": lang_name}, "style": "primary"},
        ]
    cfg = parse_kv(cm_text("otp_group_btn"))
    return [_btn_cfg_override(row[0], cfg, "code", {"{otp}": otp}), _btn_cfg_override(row[1], cfg, "lang", {"{lang}": lang_name, "{otp}": otp})]

def detect_language(text):
    if not text: return "#EN"
    text_str = str(text)

    # 1. Accurate alphabet detection using Unicode Block (100% Accurate for scripts)
    if any('\u0600' <= c <= '\u06ff' for c in text_str): return "#AR" # Arabic / Persian / Urdu
    if any('\u0980' <= c <= '\u09ff' for c in text_str): return "#BN" # Bengali
    if any('\u0900' <= c <= '\u097f' for c in text_str): return "#HI" # Hindi / Marathi / Nepali
    if any('\u0a00' <= c <= '\u0a7f' for c in text_str): return "#PA" # Punjabi (Gurmukhi)
    if any('\u0a80' <= c <= '\u0aff' for c in text_str): return "#GU" # Gujarati
    if any('\u0b00' <= c <= '\u0b7f' for c in text_str): return "#OR" # Odia
    if any('\u0b80' <= c <= '\u0bff' for c in text_str): return "#TA" # Tamil
    if any('\u0c00' <= c <= '\u0c7f' for c in text_str): return "#TE" # Telugu
    if any('\u0c80' <= c <= '\u0cff' for c in text_str): return "#KN" # Kannada
    if any('\u0d00' <= c <= '\u0d7f' for c in text_str): return "#ML" # Malayalam
    if any('\u0d80' <= c <= '\u0dff' for c in text_str): return "#SI" # Sinhala
    if any('\u0e00' <= c <= '\u0e7f' for c in text_str): return "#TH" # Thai
    if any('\u0e80' <= c <= '\u0eff' for c in text_str): return "#LO" # Lao
    if any('\u0f00' <= c <= '\u0fff' for c in text_str): return "#BO" # Tibetan
    if any('\u1000' <= c <= '\u109f' for c in text_str): return "#MY" # Burmese (Myanmar)
    if any('\u1200' <= c <= '\u137f' for c in text_str): return "#AM" # Amharic (Ethiopic)
    if any('\u1780' <= c <= '\u17ff' for c in text_str): return "#KM" # Khmer
    if any('\u10a0' <= c <= '\u10ff' for c in text_str): return "#KA" # Georgian
    if any('\u0530' <= c <= '\u058f' for c in text_str): return "#HY" # Armenian
    if any('\u0590' <= c <= '\u05ff' for c in text_str): return "#HE" # Hebrew
    if any('\u0370' <= c <= '\u03ff' for c in text_str): return "#EL" # Greek
    if any('\u0400' <= c <= '\u04ff' for c in text_str): return "#RU" # Russian / Ukrainian (Cyrillic)
    if any('\u4e00' <= c <= '\u9fff' for c in text_str): return "#ZH" # Chinese
    if any('\u3040' <= c <= '\u309f' or '\u30a0' <= c <= '\u30ff' for c in text_str): return "#JA" # Japanese
    if any('\uac00' <= c <= '\ud7af' for c in text_str): return "#KO" # Korean

    # 2. Language detection using OTP Keywords (Latin script languages)
    text_lower = text_str.lower()
    
    # Asian / Pacific
    if any(w in text_lower for w in ["kode verifikasi", "jangan bagikan", "rahasia"]): return "#ID" # Indonesian
    if any(w in text_lower for w in ["kod pengesahan", "jangan kongsi"]): return "#MS" # Malay
    if any(w in text_lower for w in ["mã của bạn", "không chia sẻ", "mã xác minh"]): return "#VN" # Vietnamese
    if any(w in text_lower for w in ["ang iyong code", "huwag ibahagi"]): return "#TL" # Tagalog / Filipino
    
    # European / Americas
    if any(w in text_lower for w in ["código", "tu código", "verificación", "no compartas"]): return "#ES" # Spanish
    if any(w in text_lower for w in ["seu código", "código de verificação", "não compartilhe"]): return "#PT" # Portuguese
    if any(w in text_lower for w in ["code secret", "ne partagez pas", "votre code"]): return "#FR" # French
    if any(w in text_lower for w in ["dein code", "bestätigungscode", "nicht teilen"]): return "#DE" # German
    if any(w in text_lower for w in ["il tuo codice", "codice di verifica", "non condividere"]): return "#IT" # Italian
    if any(w in text_lower for w in ["twój kod", "nie udostępniaj", "kod weryfikacyjny"]): return "#PL" # Polish
    if any(w in text_lower for w in ["doğrulama kodu", "paylaşmayın", "onay kodu"]): return "#TR" # Turkish
    if any(w in text_lower for w in ["jouw code", "verificatiecode", "niet delen"]): return "#NL" # Dutch
    if any(w in text_lower for w in ["din kod", "verifieringskod", "dela inte"]): return "#SV" # Swedish
    if any(w in text_lower for w in ["bekræftelseskode", "del ikke"]): return "#DA" # Danish
    if any(w in text_lower for w in ["bekreftelseskode", "ikke del"]): return "#NO" # Norwegian
    if any(w in text_lower for w in ["vahvistuskoodi", "älä jaa"]): return "#FI" # Finnish
    if any(w in text_lower for w in ["váš kód", "ověřovací kód", "nesdílejte"]): return "#CS" # Czech
    if any(w in text_lower for w in ["overovací kód", "nezdieľajte"]): return "#SK" # Slovak
    if any(w in text_lower for w in ["ellenőrző kód", "ne oszd meg"]): return "#HU" # Hungarian
    if any(w in text_lower for w in ["codul tău", "codul de verificare", "nu partaja"]): return "#RO" # Romanian
    if any(w in text_lower for w in ["kontrolni kod", "kod za potvrdu", "ne delite"]): return "#HR" # Croatian/Serbian
    if any(w in text_lower for w in ["код за потвърждение", "не споделяйте"]): return "#BG" # Bulgarian
    if any(w in text_lower for w in ["ваш код", "код підтвердження"]): return "#UK" # Ukrainian
    
    # African
    if any(w in text_lower for w in ["msimbo wako", "usishiriki"]): return "#SW" # Swahili
    if any(w in text_lower for w in ["verifikasiekode", "moenie deel nie"]): return "#AF" # Afrikaans
    
    # 3. Default if none of the above matches
    return "#EN"

def parse_chat_id(text):
    text = text.strip()
    if text.startswith("-100") or (text.startswith("-") and text[1:].isdigit()):
        return text
    if "t.me/" in text:
        parts = text.split("/")
        username = parts[-1]
        if username: return "@" + username if not username.startswith("@") else username
    if text.startswith("@"):
        return text
    return "@" + text

def is_admin(user_id):
    return user_id in bot_settings["admins"] or user_id == OWNER_ID

def _get_fj_chat_id(entry):
    if isinstance(entry, dict):
        return entry.get("chat_id", "")
    return entry

def _get_fj_info(entry):
    if isinstance(entry, dict):
        return entry
    return {"chat_id": entry, "type": "channel", "title": str(entry), "invite_link": "", "is_private": False}

def auto_detect_chat(chat_id_raw):
    res = api_call("getChat", {"chat_id": chat_id_raw})
    if not res.get("ok"):
        return None
    chat = res["result"]
    chat_type = chat.get("type", "")
    title = chat.get("title", str(chat_id_raw))
    username = chat.get("username", "")
    is_private = not bool(username)
    if chat_type in ["supergroup", "group"]:
        detected_type = "group"
    else:
        detected_type = "channel"
    invite_link = ""
    if is_private:
        link_res = api_call("exportChatInviteLink", {"chat_id": chat_id_raw})
        if link_res.get("ok"):
            invite_link = link_res["result"]
    else:
        invite_link = f"https://t.me/{username}"
    return {
        "chat_id": str(chat.get("id", chat_id_raw)),
        "type": detected_type,
        "title": title,
        "invite_link": invite_link,
        "is_private": is_private
    }

def check_force_join(user_id):
    if not bot_settings["fj_on"] or not bot_settings["fj_channels"]: return True
    if is_admin(user_id): return True
    for entry in bot_settings["fj_channels"]:
        ch = _get_fj_chat_id(entry)
        res = api_call("getChatMember", {"chat_id": ch, "user_id": user_id})
        if not res.get("ok"):
            # API error হলে (bot not admin বা অন্য কারণ) — skip করুন, block করবেন না
            continue
        status = res["result"].get("status", "left")
        if status in ["left", "kicked"]:
            return False
    return True

def send_force_join_msg(chat_id):
    kb = []
    for entry in bot_settings["fj_channels"]:
        info = _get_fj_info(entry)
        ch_type = info.get("type", "channel")
        title = info.get("title", "")
        invite_link = info.get("invite_link", "")
        ch_id = info.get("chat_id", "")
        if invite_link:
            url = invite_link
        elif str(ch_id).startswith("@"):
            url = f"https://t.me/{ch_id.replace('@', '')}"
        else:
            url = f"https://t.me/{ch_id}"
        type_label = "Channel" if ch_type == "channel" else "Group"
        btn_text = f"Join {type_label}: {title}" if title else f"Join {type_label}"
        kb.append([{"text": btn_text, "icon_custom_emoji_id": "5789428375261023681", "url": url, "style": "primary"}])
    kb.append([{"text": "Check Joined", "icon_custom_emoji_id": "5352694861990501856", "callback_data": "check_fj", "style": "primary"}])
    send_message(chat_id, render_body_text(f"{PEM['warn']} <b>Please join our channels/groups to use the bot!</b>"), reply_markup={"inline_keyboard": kb})

def is_user_banned(user_id):
    if is_admin(user_id): return False
    if user_id in user_banned_cache and time.time() - user_banned_cache[user_id]['time'] < 60:
        return user_banned_cache[user_id]['banned']
    local_u = _get_local_user(user_id)
    banned = local_u.get("banned", False)
    user_banned_cache[user_id] = {'banned': banned, 'time': time.time()}
    return banned

# ==========================================
# Captcha Auto Login & Parsing Core
# ==========================================
def extract_otp_code(text):
    clean_text = re.sub(r'[\u200B-\u200D\uFEFF]', '', str(text))

    # 1. Multi-part OTPs (e.g. 123-456 or 809-761)
    multi_part = re.search(r'(\d{3}[-\s]+\d{3})|(\d{2}[-\s]+\d{2}[-\s]+\d{2})', clean_text)
    if multi_part:
        # Keep hyphen (-) if present, but remove spaces and join together
        return multi_part.group(0).replace(" ", "")

    # 2. Keyword-based extraction
    otp_keywords = ['code', 'is', 'otp', 'pin', 'verification', 'auth', 'رمز', 'your code']
    keywords_pattern = '|'.join(otp_keywords)
    keyword_match = re.search(rf'(?:{keywords_pattern})\s*(?:is|:|-|=)?\s*([a-z0-9]{{4,10}})', clean_text, re.I)
    if keyword_match and keyword_match.group(1).isdigit():
        return keyword_match.group(1)
        
    keyword_match_rev = re.search(rf'([a-z0-9]{{4,10}})\s*(?:is your|is the|code)', clean_text, re.I)
    if keyword_match_rev and keyword_match_rev.group(1).isdigit():
        return keyword_match_rev.group(1)

    # 3. Google OTP
    g_match = re.search(r'G-(\d{6})', clean_text, re.IGNORECASE)
    if g_match: return g_match.group(1)

    # 4. Digit sequences fallback
    digit_matches = re.findall(r'(?<!\d)\d{4,8}(?!\d)', clean_text)
    if digit_matches: return digit_matches[0]

    return None

def parse_panel_response(response_text, p_config=None):
    results = []
    p_type = p_config.get("type", "API Panel") if p_config else "API Panel"
    
    n_col_name = p_config.get("num_col_name", "number").lower() if p_config else "number"
    m_col_name = p_config.get("msg_col_name", "message").lower() if p_config else "message"
    n_idx = int(p_config.get("num_col_idx", 1)) - 1 if p_config and p_config.get("num_col_idx") else 1
    m_idx = int(p_config.get("msg_col_idx", 2)) - 1 if p_config and p_config.get("msg_col_idx") else 2

    if p_type == "Auto Captcha Panel":
        try:
            soup = BeautifulSoup(response_text, 'html.parser')
            tables = soup.find_all('table')
            
            for table in tables:
                rows = table.find_all('tr')
                if not rows: continue
                
                # 🌟 Option 1 + Smart HTML Detection: Find correct position using column name and user-given serial
                final_n_idx = n_idx
                final_m_idx = m_idx
                
                # Check first row (Header) and match actual column serial
                header_cells = rows[0].find_all(['th', 'td'])
                for i, cell in enumerate(header_cells):
                    c_text = cell.get_text(strip=True).lower()
                    if n_col_name in c_text: final_n_idx = i
                    if m_col_name in c_text: final_m_idx = i

                for row in rows:
                    cols = row.find_all(['td', 'th'])
                    
                    # Will not take data from header rows (where all th exist)
                    if all(c.name == 'th' for c in cols): continue
                    
                    if len(cols) > max(final_n_idx, final_m_idx):
                        # Extract text from HTML table
                        num_text = cols[final_n_idx].get_text(separator=" ", strip=True)
                        msg_text = cols[final_m_idx].get_text(separator=" ", strip=True)
                        
                        clean_num = re.sub(r'\D', '', num_text)
                        
                        # Ensure number is actually 5-18 digits (to avoid random text)
                        if clean_num and 5 <= len(clean_num) <= 18:
                            otp = extract_otp_code(msg_text)
                            if otp and len(msg_text) > 4:
                                results.append({"number": clean_num, "message": msg_text, "otp": otp})
        except Exception as e:
            print(f"⚠️ Panel HTML parse error: {e}")
    else:
        try:
            data = json.loads(response_text)
            temp_results = []
            
            def process_item(item):
                pot_nums_list = []
                pot_msg = None
                values = []
                
                if isinstance(item, dict):
                    # 1. First try searching by known JSON Key (e.g.: num, phone, sms)
                    lower_keys = {str(k).lower(): v for k, v in item.items()}
                    for k in ["number", "num", "phone", "msisdn", "sender"]:
                        if k in lower_keys:
                            clean_val = re.sub(r'\D', '', str(lower_keys[k]))
                            if 5 <= len(clean_val) <= 18:
                                if clean_val not in pot_nums_list: pot_nums_list.append(clean_val)
                    for k in ["message", "msg", "sms", "content", "text"]:
                        if k in lower_keys:
                            val = str(lower_keys[k])
                            if len(val) > 4:
                                pot_msg = val
                                break
                    values = list(item.values())
                elif isinstance(item, list):
                    values = item

                # 2. If not found by Key, then Smart Blind Scan (check all values)
                for v in values:
                    if isinstance(v, (dict, list)) or v is None: continue
                    v_str = str(v).strip()
                    
                    # Number Detection: 7 to 18 digits
                    clean_v = re.sub(r'\D', '', v_str)
                    if 7 <= len(clean_v) <= 18 and not re.search(r'[a-zA-Z]', v_str):
                        # Logic to skip Date/Time/IP
                        if not re.search(r'\d{4}[-/]\d{2}[-/]\d{2}', v_str) and not re.search(r'\d{2}:\d{2}:\d{2}', v_str) and "." not in v_str:
                            if clean_v not in pot_nums_list:
                                pot_nums_list.append(clean_v)
                    
                    # Message Detection: more than 5 characters and not just numbers
                    if len(v_str) > 4 and not v_str.isdigit():
                        if extract_otp_code(v_str):
                            if pot_msg is None or len(v_str) > len(pot_msg):
                                pot_msg = v_str
                                
                # 🌟 3. Multiple Numbers Logic (User Priority > Second Number > First Number)
                pot_num = None
                if pot_nums_list:
                    matched_user_num = None
                    for n in pot_nums_list:
                        # Check if this number exists in user assigned number list
                        if number_is_owned(n):      # fast set lookup (called for every row of the list)
                            matched_user_num = n
                            break
                    
                    if matched_user_num:
                        pot_num = matched_user_num
                    elif len(pot_nums_list) >= 2:
                        pot_num = pot_nums_list[1] # If not with user, directly take the second number
                    else:
                        pot_num = pot_nums_list[0]
                            
                if pot_num and pot_msg:
                    otp = extract_otp_code(pot_msg)
                    if otp:
                        temp_results.append({"number": pot_num, "message": pot_msg, "otp": otp})
                        
            def traverse_json(node):
                if isinstance(node, list):
                    if len(node) > 0 and not isinstance(node[0], (dict, list)):
                        # It's a flat list representing one record
                        process_item(node)
                    for child in node:
                        if isinstance(child, (dict, list)):
                            traverse_json(child)
                elif isinstance(node, dict):
                    process_item(node)
                    for val in node.values():
                        if isinstance(val, (dict, list)):
                            traverse_json(val)

            traverse_json(data)
            
            # Remove duplicates
            seen = set()
            for r in temp_results:
                uid = f"{r['number']}_{r['otp']}"
                if uid not in seen:
                    seen.add(uid)
                    results.append(r)
        except: pass
        
    return results

# 🌟 Advanced Automated Background Captcha Solver 🌟
def attempt_auto_login(p, idx):
    login_url = p.get("login_url", "").strip()
    if not login_url.startswith("http"):
        login_url = "http://" + login_url
        
    if not login_url.lower().endswith('/login') and not login_url.lower().endswith('.php'):
        login_url = f"{login_url.rstrip('/')}/login"
        
    session = requests.Session()
    session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'
    })
    
    try:
        res = session.get(login_url, timeout=15)
        soup = BeautifulSoup(res.text, 'html.parser')
        all_text = res.text
        
        # 1. SOLVE CAPTCHA (Exact bot 3.py logic)
        captcha_match = re.search(r'(\d+\s*[\+\-\*]\s*\d+)\s*[=\?:]', all_text)
        if not captcha_match:
            captcha_match = re.search(r'what is\s*(\d+\s*[\+\-\*]\s*\d+)', all_text, re.I)
        if not captcha_match:
            elements = soup.find_all(["label", "div", "span", "p", "strong"])
            for el in elements:
                txt = el.get_text(separator=" ", strip=True)
                if any(op in txt for op in ["+", "-", "*"]):
                    m = re.search(r'(\d+\s*[\+\-\*]\s*\d+)', txt)
                    if m:
                        captcha_match = m
                        break
                        
        captcha_text = captcha_match.group(1) if captcha_match else "0 + 0"
        answer = "0"
        m2 = re.search(r'(\d+)\s*([\+\-\*])\s*(\d+)', captcha_text)
        if m2:
            a, op, b = int(m2.group(1)), m2.group(2), int(m2.group(3))
            if op == '+': answer = str(a + b)
            elif op == '-': answer = str(a - b)
            elif op == '*': answer = str(a * b)

        # 2. FIND FORM
        form = soup.find("form")
        if not form:
            p["login_status"] = "❌ No login form found"
            return False
            
        action = form.get("action")
        from urllib.parse import urljoin, urlparse, parse_qs
        post_url = urljoin(login_url, action) if action else login_url

        form_data = {}
        for hidden in form.find_all("input", type="hidden"):
            name = hidden.get("name")
            if name: form_data[name] = hidden.get("value") or ""
        
        def _fmatch(keywords):
            def _check(val):
                if not val: return False
                v = val.lower()
                return any(k in v for k in keywords)
            return _check

        user_input = (
            form.find("input", {"name": _fmatch(["user", "email", "id"])}) or
            form.find("input", {"type": "text", "placeholder": _fmatch(["user", "email"])}) or
            form.find("input", {"type": "text"})
        )

        pass_input = (
            form.find("input", {"name": _fmatch(["pass", "password", "passwd"])}) or
            form.find("input", {"type": "password"})
        )

        captcha_input = (
            form.find("input", {"placeholder": _fmatch(["answer", "ans", "code", "verification", "value", "captcha"])}) or
            form.find("input", {"name": _fmatch(["ans", "captcha", "ver", "code"])})
        )
        
        user_field = user_input.get("name") if user_input else "username"
        pass_field = pass_input.get("name") if pass_input else "password"
        captcha_field = captcha_input.get("name") if captcha_input else "answer"

        form_data[user_field] = p.get("username", "")
        form_data[pass_field] = p.get("password", "")
        if captcha_input and captcha_field:
            form_data[captcha_field] = answer

        # 3. SUBMIT
        login_req = session.post(post_url, data=form_data, allow_redirects=True, timeout=15)
        
        # 4. VERIFY (Exact bot 3.py check logic)
        msg_link = p.get("msg_link", "").strip()
        if not msg_link.startswith("http") and msg_link != "":
            msg_link = "http://" + msg_link
            
        check_url = msg_link if msg_link else f"{login_url.split('/login')[0]}/client/SMSCDRStats"
        
        check_res = session.get(check_url, timeout=10)
        
        login_success_keywords = [
            'logout', 'log out', 'signout', 'sign out',
            'sms reports', 'dashboard', 'cdrs',
            'welcome', 'profile', 'panel', 'inbox',
            'number', 'report', 'home', 'account',
            'client', 'smscdr', 'numberpanel'
        ]
        combined_text = (login_req.text + check_res.text).lower()
        if any(kw in combined_text for kw in login_success_keywords):
            panel_sessions[idx] = session
            p["login_status"] = "✅ Active & Fetching"
            return True
        else:
            # Show detected field names to help debug
            uf = user_input.get("name") if user_input else "NOT FOUND"
            pf = pass_input.get("name") if pass_input else "NOT FOUND"
            cf = captcha_input.get("name") if captcha_input else "none"
            p["login_status"] = f"❌ Login Failed (fields: user={uf}, pass={pf}, captcha={cf})"
            return False
            
    except Exception as e:
        p["login_status"] = f"❌ Error: {str(e)[:50]}"
        
    return False

def panel_monitor_thread():
    global processed_otps, recent_traffic, panel_sessions, panel_warmup_done
    first_run = True
    while True:
        _cyc0 = time.time()
        try:
            for idx, p in enumerate(bot_settings.get("panels", [])):
              _pt0 = time.time()
              try:
                if p.get("status") == "ON":
                    
                    if p.get("type") == "Auto Captcha Panel":
                        sess = panel_sessions.get(idx)
                        
                        if not sess:
                            now = time.time()
                            if now - p.get("last_login_attempt", 0) < 30: 
                                continue 
                            p["last_login_attempt"] = now
                            
                            success = attempt_auto_login(p, idx)
                            save_db() # Save login status text to show in settings
                            if not success:
                                continue 
                            sess = panel_sessions.get(idx)
                            
                        try:
                            # 🌟 auto sessions with sAjaxSource and Fallback HTML Parser
                            parsed_data, res_text = fetch_cpt_panel_cdrs(p, sess, p["msg_link"])
                            p["login_status"] = "✅ Active & Fetching"
                        except Exception as e:
                            p["login_status"] = "❌ Session Expired (Retrying...)"
                            del panel_sessions[idx]
                            save_db()
                            continue

                    elif p.get("api_url") or p.get("full_api_url"): 
                        full_url = p.get("full_api_url", "").strip()
                        url = p.get("api_url", "").strip()
                        token = p.get("token", "").strip()
                        if not full_url and not url: continue
                        
                        urls_to_try = []
                        if full_url:
                            urls_to_try.append(full_url)
                        else:
                            if "{token}" in url or "{key}" in url:
                                urls_to_try.append(url.replace("{token}", token).replace("{key}", token))
                            elif "token=" in url or "key=" in url:
                                urls_to_try.append(url)
                            else:
                                sep = '&' if '?' in url else '?'
                                urls_to_try.append(f"{url}{sep}token={token}")
                                urls_to_try.append(f"{url}{sep}key={token}&start=0")
                                urls_to_try.append(f"{url}{sep}key={token}")
                            
                        parsed_data = []
                        # 🌟 Browser Bypass (403 Forbidden Fix)
                        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}
                        # 🌟 Zenex Network requires the API key via a "mapikey" header, not a URL param
                        zenex_target = full_url or url
                        if "zenexnetwork.com" in zenex_target:
                            zenex_key = token
                            if not zenex_key:
                                try:
                                    zenex_key = parse_qs(urlparse(zenex_target).query).get('key', [''])[0]
                                except Exception:
                                    zenex_key = ""
                            if zenex_key:
                                headers['mapikey'] = zenex_key
                        for try_url in urls_to_try:
                            try:
                                res = poll_get(try_url, headers=headers, timeout=10)
                                parsed_data = parse_panel_response(res.text, p)
                                if parsed_data:
                                    if not full_url and try_url != url and token:
                                        p["api_url"] = try_url.replace(token, "{token}")
                                        save_db()
                                    break
                            except: continue
                        if not parsed_data: continue
                    elif p.get("type") == "VoltX Panel":
                        # 🌟 VoltX SMS API Panel Monitoring
                        parsed_data = []
                        base_url = p.get("base_url", "").strip()
                        api_key = p.get("api_key", "").strip()
                        if not base_url or not api_key:
                            continue
                        getmsg_url = p.get("getmsg_url", "").strip() or f"{base_url.rstrip('/')}/success-otp"
                        headers_vx = {"Content-Type": "application/json", "mauthapi": api_key}
                        try:
                            otp_res = poll_get(getmsg_url, headers=headers_vx, timeout=15)
                            if otp_res.status_code == 200:
                                otp_data = otp_res.json()
                                otps = otp_data.get("data", {}).get("otps", [])
                                if not isinstance(otps, list):
                                    continue
                                if "lastSeenGetnumIds" not in p or not isinstance(p["lastSeenGetnumIds"], list):
                                    p["lastSeenGetnumIds"] = []
                                is_initial = len(p["lastSeenGetnumIds"]) == 0
                                updated = False
                                for item in otps:
                                    unique_key = str(item.get("otp_id", ""))
                                    msg_body = str(item.get("message", "")).strip()
                                    raw_num = str(item.get("number", ""))
                                    if unique_key and msg_body and unique_key not in p["lastSeenGetnumIds"]:
                                        p["lastSeenGetnumIds"].append(unique_key)
                                        updated = True
                                        if not is_initial:
                                            parsed_data.append({"number": raw_num, "otp": extract_otp_code(msg_body), "message": msg_body})
                                if len(p["lastSeenGetnumIds"]) > 300:
                                    p["lastSeenGetnumIds"] = p["lastSeenGetnumIds"][-300:]
                                if updated:
                                    save_db()
                                if not parsed_data:
                                    continue
                            else:
                                continue
                        except Exception as e:
                            continue

                    elif p.get("type") == "YEHUB Panel":
                        # 🌟 YEHUB/YESMS OTP Polling — VoltX-এর মতোই কাজ করে কিন্তু নিজের authkey header ও otp_url দিয়ে,
                        # আর flexible parser (parse_yehub_otp) দিয়ে — আসল response structure নিশ্চিত না হওয়ায়।
                        parsed_data = []
                        api_key = p.get("api_key", "").strip()
                        otp_url = p.get("otp_url", "").strip() or p.get("getnum_url", "").strip()
                        if not api_key or not otp_url:
                            continue
                        headers_yh = {"authkey": api_key}
                        try:
                            otp_res = poll_get(otp_url, headers=headers_yh, timeout=15)
                            if otp_res.status_code != 200 or _looks_like_html(otp_res.text or ""):
                                continue
                            otp_data = otp_res.json()
                            items = parse_yehub_otp(otp_data)
                            if "lastSeenGetnumIds" not in p or not isinstance(p["lastSeenGetnumIds"], list):
                                p["lastSeenGetnumIds"] = []
                            is_initial = len(p["lastSeenGetnumIds"]) == 0
                            updated = False
                            for item in items:
                                unique_key = str(item.get("id", ""))
                                if unique_key and unique_key not in p["lastSeenGetnumIds"]:
                                    p["lastSeenGetnumIds"].append(unique_key)
                                    updated = True
                                    if not is_initial:
                                        parsed_data.append({"number": item["number"], "otp": item.get("otp") or extract_otp_code(item.get("message", "")), "message": item.get("message", "")})
                            if len(p["lastSeenGetnumIds"]) > 300:
                                p["lastSeenGetnumIds"] = p["lastSeenGetnumIds"][-300:]
                            if updated:
                                save_db()
                            if not parsed_data:
                                continue
                        except Exception:
                            continue

                    elif p.get("type") == MULTI_TYPE:
                        # Multi Panel OTP polling (format driven by the panel's own field config)
                        parsed_data = []
                        _poll_ok = bool((p.get("base_url") or "").strip() and (p.get("otp_path") or "").strip())
                        _hq = _HOOK_QUEUES.get(multi_pid(p))
                        if not _poll_ok and not _hq:
                            continue
                        try:
                            if not isinstance(p.get("lastSeenGetnumIds"), list):
                                p["lastSeenGetnumIds"] = []
                            updated = False
                            while _hq:                       # webhook pushes (instant, no polling traffic)
                                try:
                                    item = _hq.popleft()
                                except IndexError:
                                    break
                                unique_key = str(item.get("id", ""))
                                if unique_key and unique_key not in p["lastSeenGetnumIds"]:
                                    p["lastSeenGetnumIds"].append(unique_key)
                                    updated = True
                                    parsed_data.append({"number": item["number"], "otp": item["otp"], "message": item["message"], "cli": item.get("cli", ""), "hook": True, "uid": unique_key})
                            mp_items = []
                            is_initial = False
                            if _poll_ok:
                                mp_data, mp_err = multi_http(p, "GET", p.get("otp_path"), timeout=15)
                                if mp_data is not None:
                                    mp_items = multi_extract_otps(p, mp_data)
                                    is_initial = not p.get("seeded")
                                    updated = updated or not p.get("seeded")
                                    p["seeded"] = True
                            for item in mp_items:
                                unique_key = str(item.get("id", ""))
                                if unique_key and unique_key not in p["lastSeenGetnumIds"]:
                                    p["lastSeenGetnumIds"].append(unique_key)
                                    updated = True
                                    if not is_initial:
                                        parsed_data.append({"number": item["number"], "otp": item["otp"], "message": item["message"], "cli": item.get("cli", ""), "uid": unique_key})
                            if len(p["lastSeenGetnumIds"]) > 300:
                                p["lastSeenGetnumIds"] = p["lastSeenGetnumIds"][-300:]
                            if updated:
                                save_db()
                            if not parsed_data:
                                continue
                        except Exception:
                            continue

                    else:
                        continue
                    
                    if p.get("type") not in ("Auto Captcha Panel", "VoltX Panel", "YEHUB Panel", MULTI_TYPE):
                        limit = p.get("records", 0)
                        if limit > 0: parsed_data = parsed_data[:limit]
                        
                    # Per-panel warmup: naye panel ke purane OTPs skip karo
                    panel_needs_warmup = p.get("needs_warmup", False)
                    for item in parsed_data:
                        num = item["number"]
                        otp = item["otp"]
                        msg_text = item["message"]
                        unique_id = f"{num}_{otp}"
                        if item.get("uid"):          # webhook / multi-panel rows: every SMS row is its own OTP, even if the same number gets the same code again
                            unique_id = f"{num}_{otp}_{item['uid']}"
                        
                        if unique_id not in processed_otps:
                            _track_processed_otp(unique_id)
                            range_hit(p, num, item.get("message", ""))
                            try:
                                print(f"⏱ new OTP seen | panel '{p.get('name', '?')}' | ...{str(num)[-4:]} | panel row: {str(item.get('uid', ''))[-30:] or '-'} | bot clock now: {time.strftime('%Y-%m-%d %H:%M:%S')} (UTC{time.strftime('%z') or '+0000'})")
                            except Exception:
                                pass
                            
                            # Warmup: first run ya naye panel ke purane OTPs skip karo
                            if (first_run or panel_needs_warmup) and not item.get("hook"):
                                continue
                                 
                            char, iso = get_flag_and_code(num)
                            app_full_name, prem_app_html = get_service_info_html(item.get("cli") or p.get("name", "Panel"), msg_text)
                            current_time = time.time()
                            
                            recent_traffic = [t for t in recent_traffic if current_time - t.get("time", 0) <= TRAFFIC_KEEP_SECONDS]
                            recent_traffic.append({
                                "service": app_full_name,
                                "iso": iso,
                                "flag": char,
                                "number": num,
                                "time": current_time
                            })
                            # Save to local file
                            save_local_db()
                                 
                            display_num = f"+{num}" if not str(num).startswith("+") else str(num)
                            lang = detect_language(msg_text)
                            
                            owners = find_number_owners(num)      # 🔒 only the CURRENT holder(s) of this number
                            
                            first_owner = owners[0] if owners else None
                            masked = mask_number(display_num, user_id=first_owner)
                            
                            display_msg = render_body_text(f"{get_flag_info_html(display_num)} #{iso}  {prem_app_html}  <code>{masked}</code>")
                            
                            for fw in bot_settings["fw_groups"]:
                                display_msg_fw, kb = build_group_post(display_num, masked, iso, app_full_name, prem_app_html, msg_text, otp, lang, fw)
                                # (Full Message button removed)
                                res = send_message(fw["chat_id"], display_msg_fw, reply_markup={"inline_keyboard": kb})
                                if not res.get("ok"):
                                    print(f"❌ Group send failed [{fw['chat_id']}]: {res.get('description', 'Unknown error')}")
                            
                            for owner_id in owners:
                                # Reward addition logic — এখন service+country ভিত্তিক আলাদা reward সাপোর্ট করে
                                reward = get_otp_reward_for_number(num, iso=iso, fallback=reward_service_candidates(p.get("name", "Panel"), app_full_name, msg_text=msg_text))
                                inbox_msg, inbox_kb = build_otp_inbox_post(app_full_name, iso, display_num, reward, otp, msg_text, lang, prem_app_html)
                                
                                if reward > 0:
                                    update_balance(owner_id, reward)
                                
                                res_inbox = send_message(owner_id, inbox_msg, reply_markup={"inline_keyboard": inbox_kb})
                                if not res_inbox.get("ok"):
                                    print(f"⚠️ Owner inbox send failed [{owner_id}]: {res_inbox.get('description', 'Unknown error')}")
                                _increment_local_user(owner_id, "total_otps", 1)
                                _track_leaderboard_otp(owner_id)
                            try:
                                clean_num = str(num).replace("+", "").replace(" ", "").replace("-", "").strip()
                                _track_otp_received(clean_num)
                            except: pass
              except Exception as pe:
                  print(f"⚠️ Panel '{p.get('name', '?')}' [{p.get('type', '?')}] error: {str(pe)[:100]} — অন্য panel-গুলো স্বাভাবিকভাবে চলবে।")
                  continue
              finally:
                  if p.get("status") == "ON" and p.get("type") != MULTI_TYPE or (p.get("status") == "ON" and (p.get("otp_path") or "").strip()):
                      lat_record("panel:" + str(p.get("name", "?")), (time.time() - _pt0) * 1000)     # total time this panel took in one round (fetch + processing)
        except Exception as e:
            print(f"⚠️ Panel monitor error: {str(e)[:80]}")
        if first_run:
            first_run = False
            panel_warmup_done = True
            print("🧹 Panel warmup done — old OTPs skipped, now processing new ones only.")
        # Per-panel warmup complete — flag hatao
        for p in bot_settings.get("panels", []):
            if p.get("needs_warmup"):
                p["needs_warmup"] = False
                save_db()
                print(f"🧹 Panel '{p.get('name')}' warmup done — old OTPs skipped.")
        lat_record("monitor:cycle", (time.time() - _cyc0) * 1000)     # how long ONE round over all panels takes (+ the wait below = the worst-case OTP pick-up delay)
        MONITOR_WAKE.wait(max(0.3, float(os.environ.get("PANEL_POLL_SECONDS", "0.3") or 0.3)))     # PANEL_POLL_SECONDS (default 5); a webhook OTP wakes it at once
        MONITOR_WAKE.clear()

# ==========================================
# User Management
# ==========================================
# 🌟 Local User Cache
user_cache = {}

def get_user(user_id):
    if user_id in user_cache: return user_cache[user_id]
    data = _get_local_user(user_id)
    user_cache[user_id] = data
    return data

def update_balance(user_id, amount):
    _increment_local_user(user_id, "balance", float(amount))

def add_referral(inviter_id, new_user_id):
    u_data = _get_local_user(new_user_id)
    if not u_data.get("ref_paid"):
        _update_local_user(new_user_id, {"referred_by": inviter_id, "ref_paid": True})
        reward = bot_settings.get("refer_reward", 0.2)
        update_balance(inviter_id, reward)
        _increment_local_user(inviter_id, "refer_income", reward)
        _increment_local_user(inviter_id, "total_refers", 1)
        
        ref_msg = (
            f"{PEM['gift']} <b>New Referral !</b>\n"
            f"------------------\n"
            f"\U0001f525 <b>You Received {reward} {get_currency()}</b>\n"
            f"------------------\n"
            f"{PEM['user']} <b>From User ID:</b> <code>{new_user_id}</code>"
        )
        send_message(inviter_id, render_body_text(ref_msg))

# ==========================================
# UI Keyboards & Menu Builders
# ==========================================
def get_cancel_kb():
    return {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_state", "style": "danger"}]]}

# ==========================================
# 📋 Menu Button Visibility — Admin Panel থেকে যেকোনো main menu বাটন ON/OFF করা যায়
# ==========================================
MENU_BUTTON_DEFS = {
    "get_number": {"text": "🎁 GET NUMBER", "icon_custom_emoji_id": "5337132498965010628", "style": "primary"},
    "traffic": {"text": "📊 TRAFFIC", "icon_custom_emoji_id": "5353032893096567467", "style": "success"},
    "refer": {"text": "👥 Refer", "icon_custom_emoji_id": "5420396762189831222", "style": "success"},
    "profile": {"text": "👤 PROFILE", "icon_custom_emoji_id": "5352694861990501856", "style": "primary"},
    "leaderboard": {"text": "🏆 LEADERBOARD", "icon_custom_emoji_id": "5352694861990501856", "style": "success"},
    "support": {"text": "🆘 SUPPORT", "icon_custom_emoji_id": "5420145051336485498", "style": "primary"},
    "2fa": {"text": "🔐 2FA ONLINE", "icon_custom_emoji_id": "5337255927735163754", "style": "danger"},
    "vpn_proxy": {"text": "🛡 GET VPN PROXY", "style": "primary"},   # 🛡 ট্যাপ করলে ইউজার একটা মেসেজ পায় যার বাটনে proxy bot-এর link থাকে
    "remove_cc": {"text": "🚫 Remove CC", "icon_custom_emoji_id": "5420130255174145507", "style": "danger"},
}
MENU_BUTTON_LABELS = {
    "get_number": "🎁 Get Number", "traffic": "📊 Traffic", "refer": "👥 Refer",
    "profile": "👤 Profile", "leaderboard": "🏆 Leaderboard", "support": "🆘 Support",
    "2fa": "🔐 2FA Online", "vpn_proxy": "🛡 GET VPN PROXY",
    "remove_cc": "🚫 Remove CC (on number-assigned screen)",
}
DEFAULT_MENU_BUTTONS_STATE = {
    "get_number": True, "traffic": True, "refer": True, "profile": True,
    "leaderboard": True, "support": True, "2fa": False, "vpn_proxy": True, "remove_cc": True,
}


def menu_button_on(key):
    """📋 Admin Panel > Menu Buttons (Show/Hide) এ কোনো বাটন ON/OFF করা আছে কিনা — main menu ছাড়াও অন্য স্ক্রিনে (যেমন Remove CC) ব্যবহার হয়।"""
    enabled = bot_settings.get("menu_buttons", {})
    return enabled.get(key, DEFAULT_MENU_BUTTONS_STATE.get(key, True))


def main_menu(user_id):
    on = menu_button_on

    kb = []
    row1 = [MENU_BUTTON_DEFS[k] for k in ("get_number", "traffic") if on(k)]
    if row1: kb.append(row1)
    row2 = [MENU_BUTTON_DEFS[k] for k in ("refer", "profile") if on(k)]
    if row2: kb.append(row2)
    row3 = [MENU_BUTTON_DEFS[k] for k in ("leaderboard", "support") if on(k)]   # দুটো এক সারিতে (একটা OFF থাকলে অন্যটা একাই পুরো সারি নেয়)
    if row3: kb.append(row3)
    if on("vpn_proxy"): kb.append([MENU_BUTTON_DEFS["vpn_proxy"]])
    if on("2fa"): kb.append([MENU_BUTTON_DEFS["2fa"]])

    if is_admin(user_id): 
        kb.append([{"text": "⚙️ Admin Panel", "icon_custom_emoji_id": "5420155432272438703", "style": "danger"}])
    return {"keyboard": kb, "resize_keyboard": True}

def other_menu():
    """'Other' এ ক্লিক করলে bottom keyboard বদলে এই বাটনগুলো দেখাবে।"""
    kb = [
        [{"text": "💬 Support", "icon_custom_emoji_id": "5420145051336485498", "style": "primary"}],
        [{"text": "🔙 Back", "icon_custom_emoji_id": "5267490665117275176", "style": "danger"}]
    ]
    return {"keyboard": kb, "resize_keyboard": True}

def get_admin_text():
    users_count = len(all_known_users) # 🌟 Zero Cost User Count!
    total_files = len(number_batches)
    available_nums = sum(len(b["numbers"]) for b in number_batches.values())

    txt = f"""
{PEM['admin']} <b>ADMIN CONTROL PANEL</b> {PEM['admin']}
━━━━━━━━━━━━━━━━━━

{PEM['graph']} <b>DATABASE OVERVIEW</b>
— — — — — — — — — —
{PEM['user']} Users      » {users_count}
{PEM['file']} Files      » {total_files}
{PEM['num']} Numbers    » {total_uploaded_stats}
{PEM['ok']} Assigned   » {total_assigned_stats}
{PEM['rocket']} Available  » {available_nums}

{PEM['graph']} <b>STOCK LEVEL</b>
— — — — — — — — — —
[██████░░░░░░░░░] {available_nums} free
"""
    return render_body_text(txt)

def admin_panel_keyboard():
    return {"inline_keyboard": [
        [{"text": "LEADER BOARD SYSTEM", "icon_custom_emoji_id": "5353032893096567467", "callback_data": "lb_main", "style": "primary"}],
        [{"text": "Upload Number", "icon_custom_emoji_id": "5353001161878182134", "callback_data": "upload_num", "style": "primary"},
         {"text": "Delete files", "icon_custom_emoji_id": "5422557736330106570", "callback_data": "delete_files", "style": "danger"}],
        [{"text": "Broadcast", "icon_custom_emoji_id": "5789428375261023681", "callback_data": "broadcast_msg", "style": "primary"},
         {"text": "System", "icon_custom_emoji_id": "5420155432272438703", "callback_data": "system_settings", "style": "primary"}],
        [{"text": "Used", "icon_custom_emoji_id": "5352694861990501856", "callback_data": "show_used", "style": "primary"},
         {"text": "Unused", "icon_custom_emoji_id": "5352597830089347330", "callback_data": "show_unused", "style": "primary"}],
        [{"text": "❌ Close", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "close_msg", "style": "danger"}]
    ]}

def system_settings_keyboard():
    return {"inline_keyboard": [
        [{"text": "Nexa Control", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "nexa_control", "style": "primary"}],
        [{"text": "Force Join System", "icon_custom_emoji_id": "5420517437885943844", "callback_data": "manage_fj", "style": "primary"},
         {"text": "Admin Management", "icon_custom_emoji_id": "5420145051336485498", "callback_data": "manage_admins", "style": "primary"}],
        [{"text": "📢 OTP Group", "icon_custom_emoji_id": "5190447043545438788", "callback_data": "manage_otp_groups", "style": "primary"},
         {"text": "User Management", "icon_custom_emoji_id": "5193063022226086560", "callback_data": "user_management", "style": "primary"}], 
        [{"text": "Panel MANAGEMENT", "icon_custom_emoji_id": "5336879280578138635", "callback_data": "manage_panels", "style": "primary"}],
        [{"text": "Raj Control", "icon_custom_emoji_id": "5193100774988617665", "callback_data": "abhi_control", "style": "primary"},
         {"text": "Premium Emoji", "icon_custom_emoji_id": "5352552689983067014", "callback_data": "manage_emojis", "style": "primary"}],
        [{"text": "Menu Design", "icon_custom_emoji_id": "5190751148704833975", "callback_data": "menu_design_list", "style": "primary"},
         {"text": "Test", "icon_custom_emoji_id": "5190781475468915802", "callback_data": "test_message_flow", "style": "primary"}], 
        [{"text": f"💱 Currency: {get_currency()}", "icon_custom_emoji_id": "5190576863226933563", "callback_data": "set_currency", "style": "success"}],
        [{"text": "🎯 Country Rewards", "icon_custom_emoji_id": "5352862640592949843", "callback_data": "cr_manage", "style": "success"}],
        [{"text": "🎨 Color Settings", "icon_custom_emoji_id": "5309941498500530092", "callback_data": "color_settings", "style": "success"}],
        [{"text": "📣 Upload Broadcast", "icon_custom_emoji_id": "5789428375261023681", "callback_data": "ubc", "style": "success"}],
        [{"text": "📥 OTP Receive Format", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "ibx", "style": "success"}],
        [{"text": "🖼 Button Icons (All Buttons)", "icon_custom_emoji_id": "5257969839313526622", "callback_data": "btn_icons_manage", "style": "success"}],
        [{"text": "🔤 Text Emojis (in messages)", "icon_custom_emoji_id": "5352727417842606016", "callback_data": "txt_emoji", "style": "success"}],
        [{"text": "🧹 Storage Cleanup", "icon_custom_emoji_id": "5422557736330106570", "callback_data": "storage_cleanup_view", "style": "success"}],
        [{"text": "📋 Menu Buttons (Show/Hide)", "icon_custom_emoji_id": "5190751148704833975", "callback_data": "menu_buttons_manage", "style": "success"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "primary"}]
    ]}

def get_user_management_text():
    # 🌟 Fast & Free User Management Stats!
    total = len(all_known_users)
    
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    txt = f"""➖➖➖➖➖➖➖➖
《 👋 USER VIEW 》
➖➖➖➖➖➖➖➖
📊 LIVE STATISTICS:
➖➖➖➖➖➖➖➖
🫂 TOTAL USERS: {total}
✅ VERIFIED USERS: (Hidden to save DB Cost)
🚫 BANNED USERS: (Hidden to save DB Cost)
➖➖➖➖➖➖➖➖
⌛ UPDATED: {now_str}"""
    return render_body_text(txt)

def user_management_keyboard():
    return {"inline_keyboard": [
        [{"text": "Manage Balance", "icon_custom_emoji_id": "5190576863226933563", "callback_data": "um_manage_balance", "style": "primary"},
         {"text": "Ban/Unban User", "icon_custom_emoji_id": "5334807341109908955", "callback_data": "um_ban_unban", "style": "danger"}],
        [{"text": "User Profile", "icon_custom_emoji_id": "5352861489541714456", "callback_data": "um_user_profile", "style": "primary"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
    ]}

MENU_DESIGN_ITEMS = [   # (key, label, icon, style) - every screen of the bot that can be edited
    ("start", "Edit /start Menu", "5395444784611480792", "primary"),
    ("get_number", "Edit GET NUMBER", "5337132498965010628", "success"),
    ("select_country", "Edit Select Country", "5336972142066047577", "primary"),
    ("search_number", "Edit SEARCH NUMBER", "5352552689983067014", "primary"),
    ("traffic", "Edit TRAFFIC", "5353032893096567467", "success"),
    ("refer", "Edit Refer", "5420396762189831222", "success"),
    ("profile", "Edit PROFILE", "5352694861990501856", "primary"),
    ("leaderboard", "Edit LEADERBOARD", "5352694861990501856", "success"),
    ("top_users", "Edit TOP USERS", "5352694861990501856", "success"),
    ("withdrawal", "Edit WITHDRAWAL", "5352585194295564660", "danger"),
    ("support", "Edit SUPPORT", "5420145051336485498", "primary"),
    ("two_fa", "Edit 2FA ONLINE", "5420155432272438703", "danger"),
    ("vpn_proxy", "Edit VPN PROXY", "5192739271886282680", "primary"),
    ("other", "Edit OTHER", "5395444784611480792", "primary"),
    ("main_menu", "Edit MAIN MENU (Back)", "5395444784611480792", "primary"),
    ("otp_notify", "Edit OTP Notify", "5420396762189831222", "success"),
    ("number_header", "Edit NUMBER HEADER", "5336972142066047577", "success"),
    ("otp_emoji_cfg", "Edit OTP EMOJIS", "5420155432272438703", "primary"),
    ("otp_group_btn", "Edit OTP GROUP BUTTONS", "5420155432272438703", "primary"),
    ("otp_notify_btn", "Edit OTP RECEIVE BUTTON", "5420155432272438703", "primary"),
]
# these screens have their own full editors (text + buttons + presets + preview)
MENU_DESIGN_LAUNCHERS = [("📢 OTP GROUP post", "grpfmt"), ("📥 OTP RECEIVE format", "ibx"), ("📣 UPLOAD BROADCAST", "ubc")]


def menu_design_list_keyboard():
    rows, buf = [], []
    for key, label, icon, style in MENU_DESIGN_ITEMS:
        buf.append({"text": label, "icon_custom_emoji_id": icon, "callback_data": f"md_edit_{key}", "style": style})
        if len(buf) == 2:
            rows.append(buf); buf = []
    if buf: rows.append(buf)
    for i in range(0, len(MENU_DESIGN_LAUNCHERS), 2):
        rows.append([{"text": f"Edit {lab}", "icon_custom_emoji_id": "5420155432272438703", "callback_data": cbd, "style": "success"} for lab, cbd in MENU_DESIGN_LAUNCHERS[i:i + 2]])
    return {"inline_keyboard": rows + [
        [{"text": "Reset Defaults", "icon_custom_emoji_id": "5192812028632274956", "callback_data": "md_reset_defaults", "style": "primary"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
    ]}

def menu_edit_options_keyboard(menu_key):
    rows = [[{"text": "Edit Body (Text)", "icon_custom_emoji_id": "5395444784611480792", "callback_data": f"md_text_{menu_key}", "style": "primary"}]]
    if menu_key not in CM_CFG_KEYS:
        rows.append([{"text": "Edit Inline Buttons", "icon_custom_emoji_id": "5420155432272438703", "callback_data": f"md_btns_{menu_key}", "style": "primary"}])
    if menu_key in MENU_DESIGN_PRESETS:
        rows.append([{"text": "🎨 Ready-made looks", "icon_custom_emoji_id": "5420155432272438703", "callback_data": f"md_tpl_{menu_key}", "style": "success"}])
    rows.append([{"text": "Back to Menus", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "menu_design_list", "style": "primary"}])
    return {"inline_keyboard": rows}

def menu_buttons_list_keyboard(menu_key):
    kb = []
    btns = bot_settings["custom_messages"].get(menu_key, {}).get("buttons", [])
    for idx, btn in enumerate(btns):
        kb.append([{"text": f"Del: {btn['text']}" + (" ⚡" if str(btn.get("callback_data", "")).startswith("bcx|") else ""), "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"md_delbtn_{menu_key}_{idx}", "style": "primary"}])
    kb.append([{"text": "Add Inline Button", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"md_addbtn_{menu_key}", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"md_edit_{menu_key}", "style": "primary"}])
    return {"inline_keyboard": kb}

def emoji_settings_keyboard():
    _on = premium_emoji_active()
    _ver = bot_settings.get("premium_verified")
    _active = bot_settings.get("emoji_active_set", "normal")
    _state = "ON" if _on else "OFF"
    return {"inline_keyboard": [
        [{"text": f"Premium Emoji: {_state}", "icon_custom_emoji_id": "5352694861990501856" if _on else "5318840353510408444", "callback_data": "prem_toggle", "style": "success" if _on else "danger"},
         {"text": "Test Premium", "icon_custom_emoji_id": "5352552689983067014", "callback_data": "prem_test", "style": "primary"}],
        [{"text": ("✅ Using: Premium" if _active == "premium" else "Use: Premium"), "callback_data": "use_premium_set", "style": "success" if _active == "premium" else "primary"},
         {"text": ("✅ Using: Normal" if _active == "normal" else "Use: Normal (Default)"), "callback_data": "use_normal_set", "style": "success" if _active == "normal" else "primary"}],
        [{"text": "Upload Flags (TXT)", "icon_custom_emoji_id": "5353001161878182134", "callback_data": "up_flags_txt", "style": "primary"},
         {"text": "Download Flags", "icon_custom_emoji_id": "5257969839313526622", "callback_data": "dl_flags_txt", "style": "primary"}],
        [{"text": "Upload Services (TXT)", "icon_custom_emoji_id": "5353001161878182134", "callback_data": "up_apps_txt", "style": "primary"},
         {"text": "Download Services", "icon_custom_emoji_id": "5257969839313526622", "callback_data": "dl_apps_txt", "style": "primary"}],
        [{"text": "Remove Premium Flags", "icon_custom_emoji_id": "5422557736330106570", "callback_data": "del_all_flags", "style": "danger"},
         {"text": "Remove Premium Services", "icon_custom_emoji_id": "5422557736330106570", "callback_data": "del_all_apps", "style": "danger"}],
        [{"text": "Upload Normal Flags (TXT)", "callback_data": "up_nflags_txt", "style": "primary"},
         {"text": "Download Normal Flags", "callback_data": "dl_nflags_txt", "style": "primary"}],
        [{"text": "Upload Normal Services (TXT)", "callback_data": "up_napps_txt", "style": "primary"},
         {"text": "Download Normal Services", "callback_data": "dl_napps_txt", "style": "primary"}],
        [{"text": "Add Single Emoji", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "add_single_emoji", "style": "success"}],
        [{"text": "🧹 Reset ALL Premium/Icon Data", "callback_data": "reset_all_premium_ask", "style": "danger"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
    ]}

def fj_settings_keyboard():
    status_text = 'ON' if bot_settings['fj_on'] else 'OFF'
    status_icon = "5352694861990501856" if bot_settings['fj_on'] else "5318840353510408444"
    kb = [[{"text": f"STATUS: {status_text}", "icon_custom_emoji_id": status_icon, "callback_data": "toggle_fj", "style": "primary"}]]
    for idx, entry in enumerate(bot_settings["fj_channels"]):
        info = _get_fj_info(entry)
        ch_type = info.get("type", "channel")
        title = info.get("title", str(info.get("chat_id", "")))
        is_priv = info.get("is_private", False)
        type_tag = "Channel" if ch_type == "channel" else "Group"
        priv_tag = "Private" if is_priv else "Public"
        btn_label = f"{title} [{type_tag} | {priv_tag}]"
        kb.append([{"text": btn_label, "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"del_fj_{idx}", "style": "primary"}])
    kb.append([{"text": "Add Channel / Group", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "add_fj", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
    return {"inline_keyboard": kb}

def admin_settings_keyboard():
    kb = []
    for idx, adm in enumerate(bot_settings["admins"]):
        text_btn = f"Owner: {adm}" if adm == OWNER_ID else f"Delete: {adm}"
        icon_id = "5353032893096567467" if adm == OWNER_ID else "5420130255174145507"
        cb_data = "ignore" if adm == OWNER_ID else f"del_adm_{idx}"
        kb.append([{"text": text_btn, "icon_custom_emoji_id": icon_id, "callback_data": cb_data if adm != OWNER_ID else "primary", "style": "primary"}])
    kb.append([{"text": "Add Admin", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "add_adm", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
    return {"inline_keyboard": kb}

def otp_groups_list_keyboard():
    kb = [[{"text": "🎨 Group Post Format", "icon_custom_emoji_id": "5420155432272438703", "callback_data": "grpfmt", "style": "success"}],
          [{"text": "Edit OTP Button Link", "icon_custom_emoji_id": "5420517437885943844", "callback_data": "edit_otp_link", "style": "primary"}],
          [{"text": "🔗 Edit Channel Button Link", "icon_custom_emoji_id": "5420517437885943844", "callback_data": "edit_channel_link", "style": "primary"}]]
    for idx, fg in enumerate(bot_settings["fw_groups"]):
        kb.append([{"text": f"Group: {fg['chat_id']}", "icon_custom_emoji_id": "5193063022226086560", "callback_data": f"manage_fw_{idx}", "style": "primary"}])
    kb.append([{"text": "Add Forward Group", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "add_fw", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
    return {"inline_keyboard": kb}

def nexa_control_keyboard():
    return {"inline_keyboard": [
        [{"text": "Add Nexa Key", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "add_nexa_key", "style": "success"},
         {"text": "View/Del Keys", "icon_custom_emoji_id": "5422557736330106570", "callback_data": "view_nexa_keys", "style": "primary"}],
        [{"text": "Manage Nexa Services", "icon_custom_emoji_id": "5192739271886282680", "callback_data": "manage_nexa_srv", "style": "primary"}],
        [{"text": "Search Country", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "nexa_search_country", "style": "primary"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
    ]}

def specific_fw_group_keyboard(idx):
    group = bot_settings["fw_groups"][idx]
    kb = []
    for b_idx, btn in enumerate(group.get("buttons", [])):
        kb.append([{"text": f"Del: {btn['text']}", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"del_fwbtn_{idx}_{b_idx}", "style": "primary"}])
    
    kb.append([{"text": "Add Inline Button", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"add_fwbtn_{idx}", "style": "success"}])
    kb.append([{"text": "Delete Entire Group", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"del_fw_{idx}", "style": "danger"}])
    kb.append([{"text": "Back to Groups", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_otp_groups", "style": "primary"}])
    return {"inline_keyboard": kb}

def abhi_control_keyboard():
    w_status = "ON" if bot_settings["withdraw_on"] else "OFF"
    sup_status = "ON" if bot_settings.get("support_link") else "OFF"
    grp_status = "ON" if bot_settings.get("w_group") else "OFF"
    cur = get_currency()
    return {"inline_keyboard": [
        [{"text": f"WITHDRAW: {w_status}", "icon_custom_emoji_id": "5348469219761626211", "callback_data": "abhi_toggle_w", "style": "primary"}],
        [{"text": f"MIN WITHDRAW: {bot_settings['min_withdraw']} {cur}", "icon_custom_emoji_id": "5352877703043258544", "callback_data": "abhi_min_w", "style": "primary"},
         {"text": f"OTP REWARD: {bot_settings['otp_reward']} {cur}", "icon_custom_emoji_id": "5190576863226933563", "callback_data": "abhi_otp_r", "style": "primary"}],
        [{"text": f"REFER REWARD: {bot_settings['refer_reward']} {cur}", "icon_custom_emoji_id": "5420396762189831222", "callback_data": "abhi_ref_r", "style": "primary"},
         {"text": f"COOLDOWN: {bot_settings['cooldown']}s", "icon_custom_emoji_id": "5337172996211648018", "callback_data": "abhi_cool", "style": "primary"}],
        [{"text": f"NUM/REQ: {bot_settings['num_req']}", "icon_custom_emoji_id": "5337132498965010628", "callback_data": "abhi_num_req", "style": "primary"},
         {"text": f"NUM/SHARE: {bot_settings['num_share']}", "icon_custom_emoji_id": "5352862640592949843", "callback_data": "abhi_num_share", "style": "primary"}],
        [{"text": f"RECYCLE USED NUMBERS: {'ON' if bot_settings.get('recycle_numbers') else 'OFF'}", "icon_custom_emoji_id": "5352862640592949843", "callback_data": "abhi_toggle_recycle", "style": "primary"}],
        [{"text": "📶 LATENCY (LIVE)", "callback_data": "abhi_latency", "style": "primary"}],
        [{"text": f"LIVE TRAFFIC STYLE: {'STYLE 2' if bot_settings.get('traffic_style2') else 'DEFAULT'}", "icon_custom_emoji_id": "5337172996211648018", "callback_data": "abhi_toggle_tstyle", "style": "primary"},
         {"text": f"TRAFFIC TIME: {bot_settings.get('traffic_minutes', 5)} min", "icon_custom_emoji_id": "5337172996211648018", "callback_data": "abhi_traffic_min", "style": "primary"}],
        [{"text": f"TRAFFIC ROWS (STYLE 2): {bot_settings.get('traffic_rows', 5)}", "icon_custom_emoji_id": "5337172996211648018", "callback_data": "abhi_traffic_rows", "style": "primary"}],
        [{"text": f"NUMBER OWNER TIME: {bot_settings.get('number_owner_ttl', 30)} min", "icon_custom_emoji_id": "5337172996211648018", "callback_data": "abhi_owner_ttl", "style": "primary"}],
        [{"text": f"SUPPORT LINK: {sup_status}", "icon_custom_emoji_id": "5420145051336485498", "callback_data": "abhi_sup_link", "style": "primary"},
         {"text": "W. METHODS", "icon_custom_emoji_id": "5190899075968441286", "callback_data": "manage_w_methods", "style": "primary"}],
        [{"text": f"W. GROUP: {grp_status}", "icon_custom_emoji_id": "5420517437885943844", "callback_data": "abhi_w_group", "style": "primary"},
         {"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
    ]}

def w_methods_keyboard():
    kb = []
    for idx, m in enumerate(bot_settings["w_methods"]):
        kb.append([{"text": f"Delete: {m}", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"del_wm_{idx}", "style": "danger"}])
    kb.append([{"text": "Add Method", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "add_wm", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "abhi_control", "style": "primary"}])
    return {"inline_keyboard": kb}

def typed_panels_list_keyboard(p_type):
    kb = []
    for idx, p in enumerate(bot_settings["panels"]):
        if p.get("type", "API Panel") != p_type: continue
        action_text = f"Turn OFF {p['name']}" if p['status'] == 'ON' else f"Turn ON {p['name']}"
        action_icon = "5318840353510408444" if p['status'] == 'ON' else "5192812028632274956"
        icon_id = "5420155432272438703" 
        kb.append([
            {"text": action_text, "icon_custom_emoji_id": action_icon, "callback_data": f"tog_pnl_{idx}", "style": "primary"},
            {"text": f"{p['name']}", "icon_custom_emoji_id": icon_id, "callback_data": f"conf_pnl_{idx}", "style": "primary"}
        ])
    if p_type == "API Panel": add_cb = "add_api_panel"
    elif p_type == "VoltX Panel": add_cb = "add_voltx_panel"
    elif p_type == "YEHUB Panel": add_cb = "add_yehub_panel"
    elif p_type == MULTI_TYPE: add_cb = "add_multi_panel"
    else: add_cb = "add_cpt_panel"
    if p_type == "API Panel": del_cb = "list_del_api"
    elif p_type == "VoltX Panel": del_cb = "list_del_voltx"
    elif p_type == "YEHUB Panel": del_cb = "list_del_yehub"
    elif p_type == MULTI_TYPE: del_cb = "list_del_multi"
    else: del_cb = "list_del_cpt"
    kb.append([{"text": "Add New Provider", "icon_custom_emoji_id": "5420323438508155202", "callback_data": add_cb, "style": "success"}])
    kb.append([{"text": "Delete Provider", "icon_custom_emoji_id": "5336944168944047463", "callback_data": del_cb, "style": "danger"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_panels", "style": "primary"}])
    return {"inline_keyboard": kb}

def panel_config_keyboard(idx):
    p = bot_settings["panels"][idx]
    
    kb = []
    action_text = "Turn OFF" if p['status'] == 'ON' else "Turn ON"
    action_icon = "5318840353510408444" if p['status'] == 'ON' else "5192812028632274956"
    kb.append([{"text": action_text, "icon_custom_emoji_id": action_icon, "callback_data": f"tog_pnl_{idx}", "style": "primary"}])
    
    if p["type"] == "VoltX Panel":
        kb.append([{"text": "🌐 Set Base URL", "icon_custom_emoji_id": "5336972142066047577", "callback_data": f"set_p_vbase_{idx}", "style": "primary"}])
        kb.append([{"text": "🔑 Set API Key", "icon_custom_emoji_id": "5353022963132174959", "callback_data": f"set_p_vkey_{idx}", "style": "primary"}])
        kb.append([{"text": "📥 Set GetNum URL", "icon_custom_emoji_id": "5337132498965010628", "callback_data": f"set_p_vgetnum_{idx}", "style": "primary"}])
        kb.append([{"text": "📨 Set GetMsg URL", "icon_custom_emoji_id": "5395444784611480792", "callback_data": f"set_p_vgetmsg_{idx}", "style": "primary"}])
        kb.append([{"text": "📊 Set Traffic URL", "icon_custom_emoji_id": "5352877703043258544", "callback_data": f"set_p_vtraf_{idx}", "style": "primary"}])
        kb.append([{"text": "🔧 Manage VoltX Services", "icon_custom_emoji_id": "5192739271886282680", "callback_data": f"manage_vx_srv_{idx}", "style": "primary"}])
    elif p["type"] == "YEHUB Panel":
        rec_count_text = "All (Unlimited)" if p.get('records', 0) == 0 else str(p.get('records'))
        kb.append([{"text": "🔑 Set API Key", "icon_custom_emoji_id": "5353022963132174959", "callback_data": f"set_p_ykey_{idx}", "style": "primary"}])
        kb.append([{"text": "📞 Set Get Number URL", "icon_custom_emoji_id": "5337132498965010628", "callback_data": f"set_p_ygetnum_{idx}", "style": "primary"}])
        kb.append([{"text": "📩 Set Get OTP URL", "icon_custom_emoji_id": "5395444784611480792", "callback_data": f"set_p_yotp_{idx}", "style": "primary"}])
        kb.append([{"text": "➕ Set Allocate URL", "icon_custom_emoji_id": "5420517437885943844", "callback_data": f"set_p_yalloc_{idx}", "style": "primary"}])
        kb.append([{"text": f"📊 Set Records Count: {rec_count_text}", "icon_custom_emoji_id": "5192739271886282680", "callback_data": f"set_p_yrec_{idx}", "style": "primary"}])
        kb.append([{"text": "🔧 Manage YEHUB Services", "icon_custom_emoji_id": "5192739271886282680", "callback_data": f"manage_yehub_srv_{idx}", "style": "primary"}])
    elif p["type"] == MULTI_TYPE:
        _pid = multi_pid(p)
        kb.append([{"text": "🌐 Set Base URL", "icon_custom_emoji_id": "5336972142066047577", "callback_data": f"mpf_{idx}_0", "style": "primary"}])
        kb.append([{"text": "🔑 Set API Key", "icon_custom_emoji_id": "5353022963132174959", "callback_data": f"mpf_{idx}_1", "style": "primary"}])
        kb.append([{"text": "🧩 Apply Template", "icon_custom_emoji_id": "5420155432272438703", "callback_data": f"mptpl_{idx}", "style": "primary"},
                   {"text": "⚙️ Advanced Fields", "icon_custom_emoji_id": "5192739271886282680", "callback_data": f"mpadv_{idx}", "style": "primary"}])
        if (p.get("getnum_path") or "").strip():
            kb.append([{"text": "🔧 Manage Services", "icon_custom_emoji_id": "5192739271886282680", "callback_data": f"mps|{_pid}", "style": "primary"}])
        if p.get("webhook_secret"):
            kb.append([{"text": "🔗 Webhook URL", "icon_custom_emoji_id": "5420517437885943844", "callback_data": f"mphook_{idx}", "style": "success"},
                       {"text": "🔄 New secret", "icon_custom_emoji_id": "5420155432272438703", "callback_data": f"mphookn_{idx}", "style": "danger"}])
        if (p.get("ranges_path") or "").strip() and (p.get("getnum_path") or "").strip():
            kb.append([{"text": "📥 Import Live Ranges", "icon_custom_emoji_id": "5337132498965010628", "callback_data": f"mplive|{_pid}", "style": "primary"}])
    elif p["type"] != "Auto Captcha Panel":
        rec_count_text = "All (Unlimited)" if p.get('records', 0) == 0 else str(p.get('records'))
        kb.append([{"text": "Set API URL", "icon_custom_emoji_id": "5420517437885943844", "callback_data": f"set_p_api_{idx}", "style": "primary"}])
        kb.append([{"text": "Set Token", "icon_custom_emoji_id": "5353022963132174959", "callback_data": f"set_p_tok_{idx}", "style": "primary"}])
        kb.append([{"text": "🌐 Full API (URL+Token)", "icon_custom_emoji_id": "5420517437885943844", "callback_data": f"set_p_fapi_{idx}", "style": "primary"}])
        kb.append([{"text": f"Set Records Count: {rec_count_text}", "icon_custom_emoji_id": "5192739271886282680", "callback_data": f"set_p_rec_{idx}", "style": "primary"}])
        
    kb.append([{"text": "Test Connection", "icon_custom_emoji_id": "5352694861990501856", "callback_data": f"test_p_conn_{idx}", "style": "primary"}])
    
    if p.get("type") == "Auto Captcha Panel": back_data = "manage_cpt_panels"
    elif p.get("type") == "VoltX Panel": back_data = "manage_voltx_panels"
    elif p.get("type") == "YEHUB Panel": back_data = "manage_yehub_panels"
    elif p.get("type") == MULTI_TYPE: back_data = "manage_multi_panels"
    else: back_data = "manage_api_panels"
    kb.append([{"text": "Back to Providers", "icon_custom_emoji_id": "5267490665117275176", "callback_data": back_data, "style": "primary"}])
    return {"inline_keyboard": kb}

def _traffic_minutes():
    try:
        return max(1, min(60, int(bot_settings.get("traffic_minutes", 5) or 5)))
    except (TypeError, ValueError):
        return 5


def build_traffic_ui():
    global recent_traffic
    current_time = time.time()
    MINS_LABEL = "5 hours"
    WINDOW_SECONDS = TRAFFIC_WINDOW_SECONDS     # 🌟 সবসময় গত ৫ ঘণ্টার লাইভ ট্রাফিক
    recent_traffic = [t for t in recent_traffic if current_time - t.get("time", 0) <= TRAFFIC_KEEP_SECONDS]  # স্টোরেজে ১ ঘণ্টা রাখা হয়
    window_traffic = [t for t in recent_traffic if current_time - t.get("time", 0) <= WINDOW_SECONDS]

    stats = {}
    for t in window_traffic:
        srv = t.get("service", "Unknown")
        iso = t.get("iso", "XX")
        flag = t.get("flag", "🌍")

        c_name = iso
        for code, fdata in bot_settings.get("premium_flags", {}).items():
            if fdata.get("iso") == iso:
                c_name = fdata.get("name", iso)
                break

        key = (c_name, flag, srv)
        stats[key] = stats.get(key, 0) + 1

    total_results = len(window_traffic)
    ranked = sorted(stats.items(), key=lambda x: x[1], reverse=True)

    if bot_settings.get("traffic_style2"):
        # ---- Style 2:  📊 Live Traffic (Last N Minutes)  /  <icon> Service | 🇮🇹 Country | 70.0% ----
        try:
            rows_n = max(1, min(20, int(bot_settings.get("traffic_rows", 5) or 5)))
        except (TypeError, ValueError):
            rows_n = 5
        txt = f"📊 <b>Live Traffic (Last {MINS_LABEL.title()})</b>\n\n"
        if not ranked:
            txt += "🌍 <i>No recent traffic in this window...</i>\n"
        else:
            for (c_name, flag, srv), count in ranked[:rows_n]:
                app_full_name, app_icon = get_service_info_html(srv)
                pct = (count / total_results * 100.0) if total_results else 0.0
                txt += f"{app_icon} {html.escape(str(app_full_name))} | {flag} {html.escape(str(c_name))} | <b><code>{pct:.1f}%</code></b>\n"
        txt = render_body_text(txt)
    else:
        by_country = {}
        by_service = {}
        for t in window_traffic:
            _srv = t.get("service", "Unknown")
            _iso = t.get("iso", "XX")
            _flag = t.get("flag", "🌍")
            _cn = _iso
            for _code, _fd in bot_settings.get("premium_flags", {}).items():
                if _fd.get("iso") == _iso:
                    _cn = _fd.get("name", _iso)
                    break
            _d = by_country.setdefault((_cn, _flag), {"count": 0, "svc": {}})
            _d["count"] += 1
            _d["svc"][_srv] = _d["svc"].get(_srv, 0) + 1
            by_service[_srv] = by_service.get(_srv, 0) + 1

        txt = "📊 <b>Live Traffic</b>\n➖➖➖➖➖➖➖➖\n"
        txt += f"⏱ Window: Last {MINS_LABEL}\n"
        txt += f"📩 Total OTP: <b>{total_results}</b>\n"
        txt += f"🌍 Countries: <b>{len(by_country)}</b>  |  📱 Services: <b>{len(by_service)}</b>\n"
        txt += "➖➖➖➖➖➖➖➖\n"
        if not by_country:
            txt += "🌍 <i>No recent traffic in this window...</i>\n"
        else:
            txt += "🌍 <b>Country wise OTP:</b>\n"
            for i, ((cn, fl), d) in enumerate(sorted(by_country.items(), key=lambda x: x[1]["count"], reverse=True)[:12], start=1):
                txt += f"\n{i}. {fl} <b>{html.escape(str(cn))}</b> — <b>{d['count']}</b> OTP\n"
                for _s, _c in sorted(d["svc"].items(), key=lambda x: x[1], reverse=True)[:4]:
                    _sn, _ = get_service_info_html(_s)
                    txt += f"    └ {html.escape(str(_sn))}: {_c}\n"
            txt += "\n➖➖➖➖➖➖➖➖\n📱 <b>Service wise OTP:</b>\n"
            for _s, _c in sorted(by_service.items(), key=lambda x: x[1], reverse=True)[:10]:
                _sn, _ = get_service_info_html(_s)
                txt += f"• {html.escape(str(_sn))} — <b>{_c}</b>\n"
        if len(txt) > 3900:
            txt = txt[:3850].rsplit("\n", 1)[0] + "\n…"

        txt = render_body_text(txt)
        # Menu Design -> TRAFFIC: applied only after the admin edits the text (the untouched legacy default keeps the live board exactly as before)
        try:
            _avail = sum(len(b_.get("numbers", [])) for b_ in number_batches.values())
        except Exception:
            _avail = 0
        txt = cm_wrap_board("traffic", txt, legacy_default=DEFAULT_CUSTOM_MESSAGES["traffic"]["text"],
                            repl={"{total}": total_results, "{avail}": _avail, "{assigned}": total_assigned_stats})
    kb = [[{"text": "🔄 Refresh", "icon_custom_emoji_id": "5420155432272438703", "callback_data": "refresh_traffic", "style": "success"}]]
    kb.extend(cm_custom_buttons("traffic"))

    return txt, {"inline_keyboard": kb}

# ==========================================
# Message Handler
# ==========================================
def handle_message(msg):
    global total_uploaded_stats
    chat_id = msg["chat"]["id"]
    chat_type = msg["chat"].get("type", "private")
    
    if chat_type != "private":
        return
        
    text = msg.get("text", "")
    register_user_local(chat_id) # 🌟 Save User locally for Free Broadcasts!
    remember_user_name(msg.get("from"))

    if is_user_banned(chat_id):
        send_message(chat_id, render_body_text("🚫 <b>You are banned from using this bot!</b>\nIf you think this is a mistake, please contact support."))
        return
    
    # --- REFERRAL FIX: Save inviter BEFORE Force Join ---
    if is_admin(chat_id) and text.strip().lower().split("@")[0].split(" ")[0] in ("/autotraffic", "/report"):
        if at_admin_command(chat_id, text):
            return

    if text.strip().lower().split("@")[0] == "/ping" and is_admin(chat_id):
        lat_probe()
        send_message(chat_id, render_body_text(lat_text()), reply_markup={"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "latency_refresh", "style": "success"}]]})
        return

    if text.startswith("/start"):
        parts = text.split()
        if len(parts) > 1 and parts[1].isdigit():
            inviter = int(parts[1])
            if inviter != chat_id:
                u_data = _get_local_user(chat_id)
                if not u_data.get("referred_by"):
                    _update_local_user(chat_id, {"referred_by": inviter, "ref_paid": False})
                        
    if not check_force_join(chat_id):
        send_force_join_msg(chat_id)
        return
        
    MAIN_MENU_LABELS = {"GET NUMBER", "SEARCH NUMBER", "TRAFFIC", "REFER", "WITHDRAWAL", "SUPPORT", "ADMIN PANEL", "2FA ONLINE", "OTHER", "TOP USERS", "BACK", "PROFILE", "LEADERBOARD"}
    
    is_main_cmd = False
    if _norm_button_label(text) in MAIN_MENU_LABELS or text.startswith("/start"):
        if chat_id in user_states: del user_states[chat_id]
        if chat_id in temp_data: del temp_data[chat_id]
        is_main_cmd = True
    
    if chat_id in user_states and not is_main_cmd:
        state = user_states[chat_id]
        
        # 🌟 Auto Captcha Panel Setup Flow 
        if state == "wait_for_cpanel_url" and text:
            temp_data[chat_id]["p_data"]["login_url"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_user"
            send_message(chat_id, render_body_text("2️⃣ <b>Username</b>\n➡️ Enter Panel Username:"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_user" and text:
            temp_data[chat_id]["p_data"]["username"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_pass"
            send_message(chat_id, render_body_text("3️⃣ <b>Password</b>\n➡️ Enter Panel Password:"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_pass" and text:
            temp_data[chat_id]["p_data"]["password"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_msg_link"
            send_message(chat_id, render_body_text("4️⃣ <b>Message Link</b>\n➡️ Enter the link where SMS/OTP data (JSON) comes from:"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_msg_link" and text:
            temp_data[chat_id]["p_data"]["msg_link"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_num_col_name"
            send_message(chat_id, render_body_text("5️⃣ <b>Number Column Name</b>\n➡️ What is the Number column name in Data? (e.g.: number, phone):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_num_col_name" and text:
            temp_data[chat_id]["p_data"]["num_col_name"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_num_col_idx"
            send_message(chat_id, render_body_text("6️⃣ <b>Number Column Serial</b>\n➡️ What is the Number Column Serial Number? (e.g.: 3, 5):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_num_col_idx" and text:
            if text.isdigit():
                temp_data[chat_id]["p_data"]["num_col_idx"] = int(text)
                user_states[chat_id] = "wait_for_cpanel_msg_col_name"
                send_message(chat_id, render_body_text("7️⃣ <b>Message Column Name</b>\n➡️ What is the Message/OTP column name? (e.g.: message, sms):"), reply_markup=get_cancel_kb())
            else:
                 send_message(chat_id, render_body_text("❌ Please enter a valid number serial!"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_msg_col_name" and text:
            temp_data[chat_id]["p_data"]["msg_col_name"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_msg_col_idx"
            send_message(chat_id, render_body_text("8️⃣ <b>Message Column Serial</b>\n➡️ What is the Message Column Serial Number? (e.g.: 5, 7):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_msg_col_idx" and text:
            if text.isdigit():
                temp_data[chat_id]["p_data"]["msg_col_idx"] = int(text)
                temp_data[chat_id]["p_data"]["login_status"] = "⏳ Pending Auto-Login..."
                
                # Save the panel configuration
                temp_data[chat_id]["p_data"]["needs_warmup"] = True
                bot_settings["panels"].append(temp_data[chat_id]["p_data"])
                save_db()
                
                send_message(chat_id, render_body_text(f"{PEM['ok']} <b>Auto Captcha Panel Added Successfully!</b>\nBot will now automatically solve captcha and login in background."), reply_markup=main_menu(chat_id))
                
                msg_id = temp_data[chat_id]["msg_id"]
                handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_cpt_panels", "id": "internal"})
                
                del user_states[chat_id]
                del temp_data[chat_id]
            else:
                 send_message(chat_id, render_body_text("❌ Please enter a valid number serial!"), reply_markup=get_cancel_kb())
            return

        # --- User Management Flows ---
        elif state == "wait_for_um_bal_uid" and text:
            target_uid_str = text.strip()
            if not target_uid_str.isdigit():
                send_message(chat_id, render_body_text("❌ Invalid ID! Please send a numeric User ID."), reply_markup=get_cancel_kb())
                return
            target_uid = int(target_uid_str)
            user_data = _get_local_user(target_uid)
            current_bal = user_data.get('balance', 0.0)
            temp_data[chat_id]["target_uid"] = target_uid
            user_states[chat_id] = "wait_for_um_bal_amt"
            send_message(chat_id, render_body_text(f"✅ User found!\n💰 Current Balance: {current_bal} {get_currency()}\n\n📝 Send the amount to ADD (e.g. 50) or REMOVE (e.g. -50):"), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_um_bal_amt" and text:
            try:
                amt = float(text.strip())
                target_uid = temp_data[chat_id]["target_uid"]
                old_bal = _get_local_user(target_uid).get('balance', 0.0)
                update_balance(target_uid, amt)
                new_bal = _get_local_user(target_uid).get('balance', 0.0)
                send_message(chat_id, render_body_text(f"{PEM['ok']} Balance updated!\n{PEM['user']} User: <code>{target_uid}</code>\n💰 Old: {old_bal} {get_currency()} → New: {new_bal} {get_currency()}"), reply_markup=main_menu(chat_id))
                
                if amt >= 0:
                    notif_text = f"{PEM['gift']} <b>Balance Added!</b>\n➖➖➖➖➖➖➖\n💰 <b>Amount:</b> +{amt} {get_currency()}\n💰 <b>New Balance:</b> {new_bal} {get_currency()}\n➖➖➖➖➖➖➖\n👨‍⚖️ <b>By Admin</b>"
                else:
                    notif_text = f"{PEM['warn']} <b>Balance Removed!</b>\n➖➖➖➖➖➖➖\n💰 <b>Amount:</b> {amt} {get_currency()}\n💰 <b>New Balance:</b> {new_bal} {get_currency()}\n➖➖➖➖➖➖➖\n👨‍⚖️ <b>By Admin</b>"
                send_message(target_uid, render_body_text(notif_text))
                del user_states[chat_id]
                del temp_data[chat_id]
            except ValueError:
                send_message(chat_id, render_body_text("❌ Invalid amount! Please send a number."), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_um_ban_uid" and text:
            target_uid_str = text.strip()
            if not target_uid_str.isdigit():
                send_message(chat_id, render_body_text("❌ Invalid ID!"), reply_markup=get_cancel_kb())
                return
            target_uid = int(target_uid_str)
            user_data = _get_local_user(target_uid)
            current_status = user_data.get("banned", False)
            new_status = not current_status
            _update_local_user(target_uid, {"banned": new_status})
            
            user_banned_cache[target_uid] = {'banned': new_status, 'time': time.time()}
            
            status_text = "BANNED 🚫" if new_status else "UNBANNED ✅"
            send_message(chat_id, render_body_text(f"✅ User {target_uid} has been {status_text}!"), reply_markup=main_menu(chat_id))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_um_prof_uid" and text:
            target_uid_str = text.strip()
            if not target_uid_str.isdigit():
                send_message(chat_id, render_body_text("❌ Invalid ID!"), reply_markup=get_cancel_kb())
                return
            target_uid = int(target_uid_str)
            data = _get_local_user(target_uid)
            is_verified = True if data.get('total_otps', 0) > 0 else data.get('verified', False)
            prof_text = f"""➖➖➖➖➖➖➖➖
👤 <b>USER PROFILE</b>
➖➖➖➖➖➖➖➖
🆔 ID: <code>{target_uid}</code>
💰 Balance: {data.get('balance', 0.0)} {get_currency()}
🤝 Total Refers: {data.get('total_refers', 0)}
🔐 Total OTPs: {data.get('total_otps', 0)}
✅ Verified: {is_verified}
🚫 Banned: {data.get('banned', False)}
➖➖➖➖➖➖➖➖"""
            kb = {"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "user_management", "style": "primary"}]]}
            send_message(chat_id, render_body_text(prof_text), reply_markup=kb)
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        # --- Menu Design Flow ---
        elif state == "wait_for_menu_text" and text:
            _keep_state = False
            try:
                menu_key = temp_data[chat_id]["menu_key"]
                formatted_html_text = extract_premium_html(msg)
                if menu_key in CM_CFG_KEYS:
                    formatted_html_text = text      # plain key=value lines
                    _allowed = {"otp_emoji_cfg": OTP_EMOJI_KEYS, "otp_group_btn": OTP_GROUP_BTN_KEYS, "otp_notify_btn": OTP_NOTIFY_BTN_KEYS}[menu_key]
                    _kv_err = validate_kv(formatted_html_text, _allowed)
                    if _kv_err:
                        send_message(chat_id, f"{PEM['no']} <b>Not saved:</b> {html.escape(_kv_err)}\n\nSend it again or press Cancel.", reply_markup=get_cancel_kb())
                        _keep_state = True       # stay in this step so the admin can just send a corrected version
                        return
                
                bot_settings["custom_messages"][menu_key]["text"] = formatted_html_text
                save_db()
                
                delete_message(chat_id, msg["message_id"])
                
                preview_text = render_body_text(formatted_html_text)
                success_text = f"{PEM['ok']} <b>Message Body Updated successfully!</b>\n\n🎨 <b>Editing: {menu_key.upper()}</b>\n\nPreview of current Text:\n{preview_text}"
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(success_text), reply_markup=menu_edit_options_keyboard(menu_key))
            except Exception as e:
                send_message(chat_id, f"❌ Error saving text: {e}")
            finally:
                if not _keep_state:
                    if chat_id in user_states: del user_states[chat_id]
                    if chat_id in temp_data: del temp_data[chat_id]
            return
            
        elif state == "wait_for_menu_btn" and text:
            try:
                menu_key = temp_data[chat_id]["menu_key"]
                act_btn = menu_design_parse_button(text)
                if act_btn:
                    bot_settings["custom_messages"].setdefault(menu_key, {}).setdefault("buttons", []).append(act_btn)
                    save_db()
                    delete_message(chat_id, msg["message_id"])
                    edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"{PEM['gear']} <b>Edit Inline Buttons: {menu_key.upper()}</b>"), reply_markup=menu_buttons_list_keyboard(menu_key))
                elif "-" in text:
                    parts = text.split("-", 1)
                    btn_text = parts[0].strip()
                    btn_url = parts[1].strip()
                    
                    emoji_id = None
                    _mi = re.match(r"^(.*?)\s*#(\d{8,25})$", btn_text, re.S)     # Button Text #5368324170671202286 - https://link
                    if _mi:
                        btn_text, emoji_id = _mi.group(1).strip(), _mi.group(2)
                    emoji_char = ""
                    for ent in msg.get("entities", []):
                        if ent.get("type") == "custom_emoji" and not emoji_id:
                            emoji_id = ent.get("custom_emoji_id")
                            offset = ent.get("offset", 0)
                            length = ent.get("length", 0)
                            b_text = text.encode('utf-16-le')
                            emoji_char = b_text[offset*2:(offset+length)*2].decode('utf-16-le')
                            break
                            
                    if emoji_char:
                        btn_text = btn_text.replace(emoji_char, "").strip()
                        
                    btn_data = {"text": btn_text, "url": btn_url, "style": "primary"}
                    if emoji_id:
                        btn_data["icon_custom_emoji_id"] = emoji_id
                        
                    bot_settings["custom_messages"][menu_key]["buttons"].append(btn_data)
                    save_db()
                    delete_message(chat_id, msg["message_id"])
                    edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"{PEM['gear']} <b>Edit Inline Buttons: {menu_key.upper()}</b>"), reply_markup=menu_buttons_list_keyboard(menu_key))
                else:
                    send_message(chat_id, render_body_text(f"{PEM['no']} Invalid format. Use <code>Button Text - https://link.com</code>"))
            except Exception as e:
                 pass
            finally:
                if chat_id in user_states: del user_states[chat_id]
                if chat_id in temp_data: del temp_data[chat_id]
            return

        elif state == "wait_for_test_service" and text:
            temp_data[chat_id]["service"] = text.strip()
            user_states[chat_id] = "wait_for_test_number"
            send_message(chat_id, render_body_text("📝 Send the Number (e.g. +8801712345678):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_test_number" and text:
            temp_data[chat_id]["number"] = text.strip()
            user_states[chat_id] = "wait_for_test_otp"
            send_message(chat_id, render_body_text("📝 Send the OTP (e.g. 556677):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_test_otp" and text:
            temp_data[chat_id]["otp"] = text.strip()
            user_states[chat_id] = "wait_for_test_lang"
            send_message(chat_id, render_body_text("📝 Send the Language (e.g. EN, AR):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_test_lang" and text:
            lang = text.strip().upper()
            if not lang.startswith("#"):
                lang = "#" + lang
                
            srv = temp_data[chat_id]["service"]
            num = temp_data[chat_id]["number"]
            otp = temp_data[chat_id]["otp"]
            
            masked = mask_number(num, user_id=chat_id)
            prem_flag_html = get_flag_info_html(num)
            char, iso = get_flag_and_code(num)
            app_full_name, prem_app_html = get_service_info_html(srv)
            
            for fw in bot_settings["fw_groups"]:
                msg_text, kb = build_group_post(num, masked, iso, app_full_name, prem_app_html, "Test message - no original SMS", otp, lang, fw, test=True)
                send_message(fw["chat_id"], msg_text, reply_markup={"inline_keyboard": kb})
                
            send_message(chat_id, render_body_text(f"{PEM['ok']} Test message formatted and sent to all Forward Groups!"), reply_markup=main_menu(chat_id))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_emoji_extract":
            entities = msg.get("entities", [])
            custom_emoji_id = None
            emoji_text = ""
            for ent in entities:
                if ent.get("type") == "custom_emoji":
                    custom_emoji_id = ent.get("custom_emoji_id")
                    offset = ent.get("offset", 0)
                    length = ent.get("length", 0)
                    b_text = msg.get("text", "").encode('utf-16-le')
                    emoji_text = b_text[offset*2:(offset+length)*2].decode('utf-16-le')
                    break
            
            if custom_emoji_id:
                temp_data[chat_id] = {"id": custom_emoji_id, "char": emoji_text}
                user_states[chat_id] = "wait_for_emoji_details"
                send_message(chat_id, render_body_text(f"{PEM['ok']} Emoji ID found: <code>{custom_emoji_id}</code>\n\n📌 Now type and enter the name to save it.\n\n<b>Format:</b>\n`FLAG | 880 | BD | Bangladesh`\nor\n`APP | WhatsApp`"), reply_markup=get_cancel_kb())
            else:
                send_message(chat_id, render_body_text(f"{PEM['no']} No Premium Emoji found! Please send a Custom Emoji."), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_button_icon_text" and text:
            label = _norm_button_label(text)
            if not label:
                send_message(chat_id, render_body_text("❌ Invalid text! Please type the button's label (e.g. <code>GET NUMBER</code>)."), reply_markup=get_cancel_kb())
                return
            temp_data[chat_id] = {"btn_label": label}
            user_states[chat_id] = "wait_for_button_icon_emoji"
            send_message(chat_id, render_body_text(f"📝 Target: <b>{html.escape(label)}</b>\n\nNow send any emoji (free, no Premium needed) to use as this button's icon:"), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_button_icon_emoji":
            label = temp_data.get(chat_id, {}).get("btn_label")
            if not label:
                if chat_id in user_states: del user_states[chat_id]
                return
            entities = msg.get("entities", [])
            custom_emoji_id = None
            for ent in entities:
                if ent.get("type") == "custom_emoji":
                    custom_emoji_id = ent.get("custom_emoji_id")
                    break

            if custom_emoji_id:
                bot_settings.setdefault("custom_button_icons", {})[label] = {"type": "premium", "id": custom_emoji_id}
                save_db()
                if chat_id in user_states: del user_states[chat_id]
                if chat_id in temp_data: del temp_data[chat_id]
                send_message(chat_id, render_body_text(f"✅ <b>{html.escape(label)}</b> button icon updated everywhere!"), reply_markup=system_settings_keyboard())
                return

            # 🌟 Free (সাধারণ) emoji — icon_custom_emoji_id এ বসে না, তাই বাটনের টেক্সটের শুরুতে prefix হিসেবে বসে
            free_match = FREE_EMOJI_PATTERN.search(text or "")
            if free_match:
                bot_settings.setdefault("custom_button_icons", {})[label] = {"type": "free", "char": free_match.group(0)}
                save_db()
                if chat_id in user_states: del user_states[chat_id]
                if chat_id in temp_data: del temp_data[chat_id]
                send_message(chat_id, render_body_text(f"✅ <b>{html.escape(label)}</b> button icon updated everywhere!"), reply_markup=system_settings_keyboard())
            else:
                send_message(chat_id, render_body_text("❌ Please send a valid emoji (free or Premium) — e.g. 🔥, 💯, 🎯."), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_emoji_details" and text:
            parts = [p.strip() for p in text.split("|")]
            mode = parts[0].upper()
            eid = temp_data[chat_id]["id"]
            char = temp_data[chat_id]["char"]
            
            if mode == "FLAG" and len(parts) == 4:
                code, iso, name = parts[1], parts[2], parts[3]
                bot_settings["premium_flags"][code] = {"char": char, "iso": iso.upper(), "name": name, "id": eid}
                bot_settings["premium_emoji_on"] = True
                save_db()
                send_message(chat_id, render_body_text(f"{PEM['ok']} Flag Emoji saved!\nCode: {code} | Name: {name}"), reply_markup=emoji_settings_keyboard())
            elif mode == "APP" and len(parts) == 2:
                name = parts[1]
                bot_settings["premium_apps"][name.upper()] = {"char": char, "id": eid, "name": name.title()}
                bot_settings["premium_emoji_on"] = True
                save_db()
                send_message(chat_id, render_body_text(f"{PEM['ok']} App Emoji saved!\nName: {name}"), reply_markup=emoji_settings_keyboard())
            else:
                send_message(chat_id, render_body_text(f"{PEM['no']} Wrong format!\n\nCorrect format:\n`FLAG | 880 | BD | Bangladesh`\n`APP | WhatsApp`"))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_btnicon_txt" and "document" in msg:
            doc = msg["document"]
            if not doc["file_name"].endswith(".txt"):
                send_message(chat_id, render_body_text(f"{PEM['no']} Please upload a .txt file only."))
                return
            file_id = doc["file_id"]
            file_info = requests.get(f"{BASE_URL}/getFile?file_id={file_id}").json()
            file_path = file_info["result"]["file_path"]
            content = requests.get(f"{FILE_URL}{file_path}").text
            diagnostics = {}
            parsed = parse_emoji_txt(content, "apps", diagnostics=diagnostics)
            bot_settings.setdefault("custom_button_icons", {})
            count = 0
            for label, entry in parsed.items():
                eid = entry.get("id", "")
                if eid:
                    bot_settings["custom_button_icons"][label] = {"type": "premium", "id": eid}
                else:
                    bot_settings["custom_button_icons"][label] = {"type": "free", "char": entry.get("char", "🔘")}
                count += 1
            save_db()
            del user_states[chat_id]
            result_txt = f"{PEM['ok']} {count} button icon(s) updated!"
            failed_lines = diagnostics.get("failed", [])
            if failed_lines:
                preview = "\n".join(f"<code>{html.escape(l[:60])}</code>" for l in failed_lines[:5])
                result_txt += f"\n\n{PEM['warn']} <b>{len(failed_lines)} line(s) couldn't be parsed:</b>\n{preview}"
            send_message(chat_id, render_body_text(result_txt), reply_markup=system_settings_keyboard())
            return

        elif state in ["wait_for_flag_txt", "wait_for_app_txt", "wait_for_normal_flag_txt", "wait_for_normal_app_txt"] and "document" in msg:
            doc = msg["document"]
            if not doc["file_name"].endswith(".txt"):
                send_message(chat_id, render_body_text(f"{PEM['no']} Please upload a .txt file only."))
                return
            file_id = doc["file_id"]
            file_info = requests.get(f"{BASE_URL}/getFile?file_id={file_id}").json()
            file_path = file_info["result"]["file_path"]
            content = requests.get(f"{FILE_URL}{file_path}").text
            
            is_normal = state in ("wait_for_normal_flag_txt", "wait_for_normal_app_txt")
            mode = "flags" if state in ("wait_for_flag_txt", "wait_for_normal_flag_txt") else "apps"
            target_key = ("emoji_flags_normal" if (is_normal and mode == "flags") else
                          "emoji_apps_normal" if is_normal else
                          "premium_flags" if mode == "flags" else "premium_apps")
            bot_settings.setdefault(target_key, {})

            diagnostics = {}
            parsed = parse_emoji_txt(content, mode, diagnostics=diagnostics)
            for key, entry in parsed.items():
                bot_settings[target_key][key] = dict(entry, id=("" if is_normal else entry.get("id", "")))
            count = len(parsed)
            failed_lines = diagnostics.get("failed", [])
            shared_skipped = diagnostics.get("shared_skipped", 0)
            
            if count > 0 and is_normal:
                # 🌟 Normal সেট upload করলে সেটাই এখন সক্রিয় হয়ে live table-এ যায়; premium mode ছোঁয়া হয় না (এটা তো plain/default সেট)
                bot_settings["premium_flags" if mode == "flags" else "premium_apps"] = copy.deepcopy(bot_settings[target_key])
                bot_settings["emoji_active_set"] = "normal"
            elif count > 0:
                # 🌟 Premium upload করলে ব্যাকআপে রাখা হয় (later Normal ↔ Premium সুইচ করলে হারাবে না) + অটো Premium mode ON
                bot_settings["emoji_flags_premium" if mode == "flags" else "emoji_apps_premium"] = copy.deepcopy(bot_settings[target_key])
                bot_settings["emoji_active_set"] = "premium"
                bot_settings["premium_emoji_on"] = True
                bot_settings["premium_verified"] = None
            save_db()
            result_txt = f"{PEM['ok']} Successfully loaded {count} Emojis!"
            if count > 0 and is_normal:
                result_txt += "\n\n✅ <b>Normal (Default) সেট সক্রিয়</b> — এগুলো plain emoji, তাই Telegram Premium ছাড়াই সবার কাছে ঠিকভাবে দেখাবে।"
            elif count > 0:
                _ok, _d = _premium_check(chat_id)
                if _ok is True:
                    result_txt += "\n\n🟢 <b>Premium mode ON</b> — বটের সব বাটন ও OTP forward এ এখন premium emoji/flag দেখাবে।"
                elif _ok is False:
                    result_txt += "\n\n🟡 <b>Premium mode ON</b>, কিন্তু Telegram এখন premium emoji উপেক্ষা করছে — bot owner (BotFather এ যে অ্যাকাউন্টে বট) এর Telegram Premium লাগবে। ততক্ষণ Normal (Default) emoji দেখাবে।"
                else:
                    result_txt += "\n\n🟢 <b>Premium mode ON</b>"
            if shared_skipped:
                result_txt += f"\nℹ️ {shared_skipped} line(s) skipped — same calling code shared by multiple countries (e.g. +1); the first one in the file is kept."
            if failed_lines:
                preview = "\n".join(f"<code>{html.escape(l[:60])}</code>" for l in failed_lines[:5])
                more = f"\n...and {len(failed_lines) - 5} more" if len(failed_lines) > 5 else ""
                result_txt += f"\n\n{PEM['warn']} <b>{len(failed_lines)} line(s) couldn't be parsed:</b>\n{preview}{more}\n\n💡 Expected format:\n<code>Name (code)(ISO) {{\"emoji\": \"😀\", \"id\": \"12345\"}}</code>"
            send_message(chat_id, render_body_text(result_txt), reply_markup=emoji_settings_keyboard())
            del user_states[chat_id]
            return

        elif state == "wait_for_broadcast":
            msg_id = msg["message_id"]
            send_message(chat_id, render_body_text(f"{PEM['ok']} Broadcast started..."))
            threading.Thread(target=broadcast_copymessage, args=(chat_id, msg_id)).start()
            del user_states[chat_id]
            return

        elif state == "wait_for_txt" and "document" in msg:
            doc = msg["document"]
            if not doc["file_name"].endswith(".txt"):
                send_message(chat_id, render_body_text(f"{PEM['no']} Please upload a .txt file only."))
                return
            file_id = doc["file_id"]
            file_info = requests.get(f"{BASE_URL}/getFile?file_id={file_id}").json()
            file_path = file_info["result"]["file_path"]
            file_content = requests.get(f"{FILE_URL}{file_path}").text
            
            temp_data[chat_id] = {"numbers": file_content.splitlines(), "filename": doc["file_name"]}
            user_states[chat_id] = "wait_for_service"
            send_message(chat_id, render_body_text(f"{PEM['ok']} File received.\n\n📌 Enter the service name (e.g., WHATSAPP):"), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_service" and text:
            clean_service = re.sub(r'[^A-Za-z0-9 ]+', '', text).strip()
            if len(clean_service) < 2:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid service name! Please use letters/numbers only (no emoji/symbols), e.g. <code>WHATSAPP</code>."), reply_markup=get_cancel_kb())
                return
            temp_data[chat_id]["service"] = clean_service.upper()

            # 🌟 প্রথম নম্বর থেকে country auto-detect করার চেষ্টা — পাওয়া গেলে ম্যানুয়ালি টাইপ করা লাগবে না
            detected_country = None
            for raw_num in temp_data[chat_id].get("numbers", []):
                raw_num = raw_num.strip()
                if not raw_num:
                    continue
                probe_num = raw_num if raw_num.startswith('+') else f'+{raw_num}'
                _, iso = get_flag_and_code(probe_num)
                if iso and iso != "XX":
                    detected_country = _country_name_from_iso(iso)
                break

            if detected_country:
                temp_data[chat_id]["country"] = detected_country.title()
                user_states[chat_id] = "wait_for_batch_reward"
                default_r = bot_settings.get("otp_reward", 0.0)
                send_message(chat_id, render_body_text(
                    f"{PEM['ok']} Service set.\n"
                    f"🌍 <b>Auto-detected country:</b> {_format_country_display(detected_country)} (from the uploaded numbers)\n\n"
                    f"💰 <b>Enter the OTP reward for this batch</b> ({html.escape(temp_data[chat_id]['service'])} - {html.escape(detected_country.title())}), e.g. <code>0.15</code>.\n"
                    f"Or send <code>skip</code> to keep the default reward (<b>{default_r} {get_currency()}</b>).\n\n"
                    f"❗ Wrong country? Type the correct name instead of a reward value and I'll use that."
                ), reply_markup=get_cancel_kb())
            else:
                user_states[chat_id] = "wait_for_country"
                send_message(chat_id, render_body_text(f"{PEM['ok']} Service set.\n\n🌍 Couldn't auto-detect the country from these numbers — please enter it manually (e.g., YEMEN):"), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_country" and text:
            clean_country = re.sub(r'[^A-Za-z ]+', '', text).strip()
            if len(clean_country) < 3:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid country name! Please type the full country name in letters only (no emoji/symbols, minimum 3 letters), e.g. <code>YEMEN</code>. Short codes like 'HH' aren't accepted — this must match a real country so rewards and stock work correctly."), reply_markup=get_cancel_kb())
                return
            country = clean_country.title()
            temp_data[chat_id]["country"] = country
            user_states[chat_id] = "wait_for_batch_reward"
            default_r = bot_settings.get("otp_reward", 0.0)
            send_message(chat_id, render_body_text(
                f"{PEM['ok']} Country set: {_format_country_display(country)}\n\n"
                f"💰 <b>Enter the OTP reward for this batch</b> ({html.escape(temp_data[chat_id]['service'])} - {html.escape(country)}), e.g. <code>0.15</code>.\n"
                f"Or send <code>skip</code> to keep the default reward (<b>{default_r} {get_currency()}</b>)."
            ), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_batch_reward" and text:
            # ❗ Auto-detect ভুল হলে admin এখানে country নাম টাইপ করে বদলে দিতে পারবেন (সংখ্যা বা 'skip' না হলে সেটাকেই নতুন country ধরা হবে)
            entered_check = text.strip()
            try:
                float(entered_check)
                is_number_or_skip = True
            except ValueError:
                is_number_or_skip = entered_check.lower() == "skip"
            if not is_number_or_skip:
                clean_country = re.sub(r'[^A-Za-z ]+', '', entered_check).strip()
                if len(clean_country) >= 3:
                    temp_data[chat_id]["country"] = clean_country.title()
                    default_r = bot_settings.get("otp_reward", 0.0)
                    send_message(chat_id, render_body_text(
                        f"{PEM['ok']} Country updated to {_format_country_display(clean_country)}.\n\n"
                        f"💰 Now enter the OTP reward for this batch, e.g. <code>0.15</code>, or <code>skip</code> for default (<b>{default_r} {get_currency()}</b>)."
                    ), reply_markup=get_cancel_kb())
                    return

            country = temp_data[chat_id]["country"]
            service = temp_data[chat_id]["service"]
            raw_numbers = temp_data[chat_id]["numbers"]

            reward_note = ""
            batch_reward = None
            entered = text.strip()
            if entered.lower() != "skip":
                try:
                    batch_reward = float(entered)
                    key = f"{_norm_key(service)}|{_norm_key(country)}"
                    bot_settings.setdefault("service_country_rewards", {})[key] = batch_reward
                except ValueError:
                    send_message(chat_id, render_body_text(f"{PEM['no']} Invalid value! Send a number like <code>0.15</code>, or <code>skip</code>."))
                    return

            clean_nums = []
            for num in raw_numbers:
                num = num.strip()
                if num:
                    if not num.startswith('+'): num = '+' + num
                    clean_nums.append(num)
            
            batch_id = str(uuid.uuid4())[:8]
            number_batches[batch_id] = {"filename": temp_data[chat_id]["filename"], "service": service, "country": country, "numbers": [{"num": n, "shares": 0, "used_by": []} for n in clean_nums]}
            total_uploaded_stats += len(clean_nums)
            try:
                _u = set(used_numbers_list)
                print(f"📥 upload: batch {batch_id} {service}/{country} - {len(clean_nums)} number(s), {sum(1 for n in clean_nums if n in _u)} of them had an OLD 'used' record (now treated as fresh)")
            except Exception:
                pass
            save_db()
            
            app_full_name, prem_app_html = get_service_info_html(service)
            prem_flag_html = get_flag_info_html(clean_nums[0]) if clean_nums else f"{PEM['world']} "
            effective_reward = get_otp_reward(service, country_name=country)
            reward_line = f"\n{PEM['money']} Reward: <b>{effective_reward} {get_currency()}</b>\n➖➖➖➖➖➖➖➖"
            
            broadcast_txt = f"➖➖➖➖➖➖➖➖\n《 NEW NUMBERS 》\n➖➖➖➖➖➖➖➖\n{prem_flag_html} {country} {prem_app_html} {service}\n➖➖➖➖➖➖➖➖\n📤 Total Added: <b>{len(clean_nums)}</b>{reward_line}\nUse /start to get your numbers!"
            broadcast_txt = render_body_text(broadcast_txt)
            
            # Upload Broadcast Format: default = text above (unchanged) | custom = admin template | off = no broadcast
            ubc_mode = ubc_cfg()["mode"]
            ubc_kb = None
            if ubc_mode == "custom":
                _ubc = ubc_custom(service, country, clean_nums, effective_reward)
                if _ubc:
                    broadcast_txt, ubc_kb = _ubc
            
            if ubc_mode == "off":
                send_message(chat_id, render_body_text(f"{PEM['ok']} Numbers added to local stock! (Upload broadcast is OFF - nobody was notified)"))
            else:
                send_message(chat_id, render_body_text(f"{PEM['ok']} Numbers added to local stock! Starting broadcast..."))
                
                def simple_broadcast(txt, kb=None):
                    b_session = requests.Session()
                    url = f"{BASE_URL}/sendMessage"
                    fin_markup = _finalize_markup({"inline_keyboard": kb}) if kb else None
                    for u_id in list(all_known_users):
                        try:
                            payload = {"chat_id": u_id, "text": txt, "parse_mode": "HTML", "disable_web_page_preview": True}
                            if fin_markup: payload["reply_markup"] = fin_markup
                            b_session.post(url, json=payload, timeout=5)
                        except: pass
                        time.sleep(0.035)
                threading.Thread(target=simple_broadcast, args=(broadcast_txt, ubc_kb)).start()
            
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_add_nexa_key" and text:
            bot_settings["nexa_keys"].append(text.strip())
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"✅ Nexa API Key Added! Total Keys: {len(bot_settings.get('nexa_keys', []))}"), reply_markup=nexa_control_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_add_sc" and text:
            code = text.strip().replace("+", "")
            if "search_countries" not in bot_settings: bot_settings["search_countries"] = []
            bot_settings["search_countries"].append(code)
            save_db()
            delete_message(chat_id, msg["message_id"])
            kb = []
            for idx, c in enumerate(bot_settings.get("search_countries", [])):
                kb.append([{"text": f"❌ Delete {c}", "callback_data": f"del_sc_{idx}", "style": "danger"}])
            kb.append([{"text": "➕ Add Country Code", "callback_data": "add_search_country", "style": "success"}])
            kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "nexa_control", "style": "primary"}])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("🌍 <b>Allowed Search Countries:</b>\nOnly these country codes will be allowed in Search Number."), reply_markup={"inline_keyboard": kb})
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_nx_srv_name" and text:
            clean_srv = re.sub(r'[^A-Za-z0-9 ]+', '', text).strip()
            if len(clean_srv) < 2:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid service name! Letters/numbers only, e.g. <code>WHATSAPP</code>."), reply_markup=get_cancel_kb())
                return
            srv = clean_srv.upper()
            if "nexa_services" not in bot_settings: bot_settings["nexa_services"] = {}
            if srv not in bot_settings["nexa_services"]: bot_settings["nexa_services"][srv] = {}
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": temp_data[chat_id]["msg_id"]}, "data": "manage_nexa_srv", "id": "internal"})
            del user_states[chat_id]
            return

        elif state == "wait_nx_cnt_name" and text:
            clean_cnt = re.sub(r'[^A-Za-z ]+', '', text).strip()
            if len(clean_cnt) < 3:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid country name! Full country name in letters only (min 3 letters), e.g. <code>Bangladesh</code>."), reply_markup=get_cancel_kb())
                return
            cnt = clean_cnt.title()
            srv = temp_data[chat_id]["srv"]
            if cnt not in bot_settings["nexa_services"][srv]: bot_settings["nexa_services"][srv][cnt] = []
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": temp_data[chat_id]["msg_id"]}, "data": f"nx_srv|||{srv}", "id": "internal"})
            del user_states[chat_id]
            return

        elif state == "wait_nx_addr" and text:
            srv, cnt = temp_data[chat_id]["srv"], temp_data[chat_id]["cnt"]
            new_range = text.strip().replace("+", "")
            
            if new_range not in bot_settings["nexa_services"][srv][cnt]:
                bot_settings["nexa_services"][srv][cnt].append(new_range)
                
                if "search_countries" not in bot_settings:
                    bot_settings["search_countries"] = []
                if new_range not in bot_settings["search_countries"]:
                    bot_settings["search_countries"].append(new_range)
                    
                save_db()
                
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": temp_data[chat_id]["msg_id"]}, "data": f"nx_cnt|||{srv}|||{cnt}", "id": "internal"})
            del user_states[chat_id]
            return

        elif state == "wait_nx_range_auto" and text:
            srv = temp_data[chat_id]["srv"]
            msg_id = temp_data[chat_id]["msg_id"]
            new_range = text.strip()
            probe_num = new_range if new_range.startswith('+') else f'+{new_range}'
            _, iso = get_flag_and_code(probe_num)
            detected_country = _country_name_from_iso(iso) if iso and iso != "XX" else None
            detected_country = detected_country.title() if detected_country else None

            delete_message(chat_id, msg["message_id"])
            if not detected_country:
                _ask_range_country("nx", srv, new_range.replace("+", ""), chat_id, msg_id)   # 📍 detect না হলে country বেছে নেওয়ার সুযোগ
                return

            if "nexa_services" not in bot_settings: bot_settings["nexa_services"] = {}
            bot_settings["nexa_services"].setdefault(srv, {})
            bot_settings["nexa_services"][srv].setdefault(detected_country, [])
            clean_range = new_range.replace("+", "")
            if clean_range not in bot_settings["nexa_services"][srv][detected_country]:
                bot_settings["nexa_services"][srv][detected_country].append(clean_range)
            if "search_countries" not in bot_settings: bot_settings["search_countries"] = []
            if clean_range not in bot_settings["search_countries"]:
                bot_settings["search_countries"].append(clean_range)
            save_db()
            if chat_id in user_states: del user_states[chat_id]
            if chat_id in temp_data: del temp_data[chat_id]
            send_message(chat_id, render_body_text(f"{PEM['ok']} Detected {_format_country_display(detected_country)} — range <code>{html.escape(clean_range)}</code> added!"))
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"nx_srv|||{srv}", "id": "internal"})
            return

        elif state == "wait_for_add_wm" and text:
            bot_settings["w_methods"].append(text.strip())
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("💳 <b>WITHDRAWAL METHODS</b>\n\nManage your withdrawal methods below:"), reply_markup=w_methods_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_add_fj" and text:
            raw_input = text.strip()
            # Handle private invite links (https://t.me/+xxx or https://t.me/joinchat/xxx)
            if "t.me/+" in raw_input or "t.me/joinchat/" in raw_input:
                # For private invite links, we need the numeric chat_id
                # Admin must also provide numeric ID for private chats
                delete_message(chat_id, msg["message_id"])
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("⚠️ <b>Private invite link detected!</b>\n\nPrivate channel/group ke liye numeric ID bhejein (e.g. <code>-1001234567890</code>)\n\nID kaise pata karein:\n1. Channel/Group mein koi message forward karein\n2. @userinfobot ko forward karein\n3. Woh aapko ID de dega"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_fj", "style": "danger"}]]})
                return
            parsed_id = parse_chat_id(raw_input)
            detected = auto_detect_chat(parsed_id)
            if detected:
                bot_settings["fj_channels"].append(detected)
                save_db()
                delete_message(chat_id, msg["message_id"])
                type_label = "Channel" if detected["type"] == "channel" else "Group"
                priv_label = "Private" if detected["is_private"] else "Public"
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"✅ <b>Successfully Added!</b>\n\n{type_label} | {priv_label}\n📌 Title: <b>{detected['title']}</b>\n🆔 ID: <code>{detected['chat_id']}</code>\n🔗 Link: {detected.get('invite_link', 'N/A')}"), reply_markup=fj_settings_keyboard())
            else:
                delete_message(chat_id, msg["message_id"])
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("❌ <b>Error!</b> Bot is not admin in this channel/group ya invalid ID hai.\n\nMake sure:\n1. Bot ko channel/group mein add karein\n2. Bot ko admin banaayein\n3. Phir dobara try karein"), reply_markup={"inline_keyboard": [[{"text": "🔄 Try Again", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "add_fj", "style": "primary"}, {"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_fj", "style": "primary"}]]})
            del user_states[chat_id]
            del temp_data[chat_id]
            return
            
        elif state == "wait_for_add_adm" and text:
            if text.isdigit():
                bot_settings["admins"].append(int(text))
                save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("👥 <b>ADMIN MANAGEMENT</b>\nManage your bot admins below:"), reply_markup=admin_settings_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_add_fw_id" and text:
            parsed_chat_id = _parse_chat_identifier(text)
            bot_settings["fw_groups"].append({"chat_id": parsed_chat_id, "buttons": []})
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"🛡 <b>OTP GROUP MANAGEMENT</b>\n✅ Added: <code>{html.escape(parsed_chat_id)}</code>\n\n⚠️ Make sure the bot is an <b>admin</b> in that group/channel, otherwise forwarding will fail silently.\n\nManage settings below:"), reply_markup=otp_groups_list_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return
            
        elif state == "wait_for_add_fw_btn" and text:
            fw_idx = temp_data[chat_id]["fw_idx"]
            if "-" in text:
                parts = text.split("-", 1)
                btn_text = parts[0].strip()
                btn_url = parts[1].strip()
                
                emoji_id = None
                emoji_char = ""
                for ent in msg.get("entities", []):
                    if ent.get("type") == "custom_emoji":
                        emoji_id = ent.get("custom_emoji_id")
                        offset = ent.get("offset", 0)
                        length = ent.get("length", 0)
                        b_text = text.encode('utf-16-le')
                        emoji_char = b_text[offset*2:(offset+length)*2].decode('utf-16-le')
                        break
                
                if emoji_char:
                    btn_text = btn_text.replace(emoji_char, "").strip()
                    
                btn_data = {"text": btn_text, "url": btn_url, "style": "primary"}
                if emoji_id:
                    btn_data["icon_custom_emoji_id"] = emoji_id
                    
                bot_settings["fw_groups"][fw_idx]["buttons"].append(btn_data)
                save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"🛡 <b>Manage Group:</b> {bot_settings['fw_groups'][fw_idx]['chat_id']}"), reply_markup=specific_fw_group_keyboard(fw_idx))
            del user_states[chat_id]
            del temp_data[chat_id]
            return
            
        elif state == "wait_for_otp_link" and text:
            new_link = text.strip()
            if not re.match(r'^https?://', new_link):
                send_message(chat_id, render_body_text(f"{PEM['no']} এটা একটা বৈধ লিংক না (http:// বা https:// দিয়ে শুরু হতে হবে)।\nChat ID (যেমন <code>-100...</code>) বা username দেওয়া যাবে না — পুরো লিংক দিন, যেমন <code>https://t.me/yourgroup</code>।"), reply_markup=get_cancel_kb())
                return
            bot_settings["otp_link"] = new_link
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("🛡 <b>OTP GROUP MANAGEMENT</b>\nManage settings below:"), reply_markup=otp_groups_list_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_channel_link" and text:
            bot_settings["channel_link"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("🛡 <b>OTP GROUP MANAGEMENT</b>\nManage settings below:"), reply_markup=otp_groups_list_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state in ("wait_grpfmt_text", "wait_grpfmt_layout") and text:
            td = temp_data[chat_id]
            cfg = group_fmt_cfg()
            if state == "wait_grpfmt_text":
                new_text = extract_premium_html(msg) or text
                new_layout = cfg["layout"] or GROUP_FMT_PRESETS["style2"]["layout"]
            else:
                new_text = cfg["text"] or GROUP_FMT_PRESETS["style2"]["text"]
                new_layout = text.strip()
            g_err = group_fmt_validate(new_text, new_layout)
            if g_err:
                send_message(chat_id, f"{PEM['no']} <b>Not saved:</b> {html.escape(g_err)}\n\nSend it again or press Cancel.", reply_markup=get_cancel_kb())
                return
            bot_settings["group_format"] = {"mode": "custom", "text": new_text, "layout": new_layout}
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, td["msg_id"], group_fmt_menu_text(), reply_markup=group_fmt_menu_kb())
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_txt_emoji" and text:
            ch, eid, t_err = parse_text_emoji_input(msg)
            if t_err:
                send_message(chat_id, f"{PEM['no']} {html.escape(t_err)}", reply_markup=get_cancel_kb())
                return
            bot_settings.setdefault("custom_body_emojis", {})[ch] = eid
            save_db()
            delete_message(chat_id, msg["message_id"])
            _t, _k = txt_emoji_menu()
            edit_message(chat_id, temp_data[chat_id]["msg_id"], _t, reply_markup=_k)
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state in ("wait_ubc_text", "wait_ubc_layout") and text:
            td = temp_data[chat_id]
            cfg = ubc_cfg()
            if state == "wait_ubc_text":
                new_text = extract_premium_html(msg) or text
                new_layout = cfg["layout"]
            else:
                new_text = cfg["text"] or UBC_PRESETS["starter"]["text"]
                new_layout = "" if text.strip() == "-" else text.strip()
            u_err = ubc_validate(new_text, new_layout)
            if u_err:
                send_message(chat_id, f"{PEM['no']} <b>Not saved:</b> {html.escape(u_err)}\n\nSend it again or press Cancel.", reply_markup=get_cancel_kb())
                return
            bot_settings["upload_broadcast"] = {"mode": "custom", "text": new_text, "layout": new_layout}
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, td["msg_id"], ubc_menu_text(), reply_markup=ubc_menu_kb())
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state in ("wait_ibx_text", "wait_ibx_layout") and text:
            td = temp_data[chat_id]
            cfg = ibx_cfg()
            if state == "wait_ibx_text":
                new_text = extract_premium_html(msg) or text
                new_layout = cfg["layout"]
            else:
                new_text = cfg["text"] or IBX_PRESETS["style2"]["text"]
                new_layout = "" if text.strip() == "-" else text.strip()
            i_err = ibx_validate(new_text, new_layout)
            if i_err:
                send_message(chat_id, f"{PEM['no']} <b>Not saved:</b> {html.escape(i_err)}\n\nSend it again or press Cancel.", reply_markup=get_cancel_kb())
                return
            bot_settings["inbox_format"] = {"mode": "custom", "text": new_text, "layout": new_layout}
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, td["msg_id"], ibx_menu_text(), reply_markup=ibx_menu_kb())
            del user_states[chat_id]; del temp_data[chat_id]
            return

        # 🧩 Multi Panel text-input states
        elif state == "wait_mp_field" and text:
            td = temp_data[chat_id]
            idx, field, msg_id = td["p_idx"], td["field"], td["msg_id"]
            p = bot_settings["panels"][idx]
            val = text.strip()
            if val == "-": val = ""
            if field == "getnum_method":
                val = (val or "POST").upper()
                if val not in ("POST", "GET"):
                    send_message(chat_id, render_body_text(f"{PEM['no']} Method must be POST or GET."), reply_markup=get_cancel_kb())
                    return
            if field in ("getnum_body", "extra_headers") and val:
                chk = val.replace("{range}", "x").replace("{rid}", "x").replace("{plus_range}", "x").replace("{api_key}", "x")
                try:
                    json.loads(chk)
                except Exception:
                    send_message(chat_id, render_body_text(f"{PEM['no']} This must be valid JSON. Try again:"), reply_markup=get_cancel_kb())
                    return
            p[field] = val
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, msg_id, render_body_text(multi_panel_text(p)), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_mp_live_name" and text:
            pid, si, msg_id = temp_data[chat_id]["pid"], temp_data[chat_id]["si"], temp_data[chat_id]["msg_id"]
            mp = multi_panel_by_pid(pid)
            svcs, _e = multi_live_catalog(mp) if mp else (None, None)
            if not svcs or not (0 <= si < len(svcs)):
                send_message(chat_id, render_body_text(f"{PEM['no']} List changed - open Import again."))
                del user_states[chat_id]; del temp_data[chat_id]
                return
            orig = svcs[si]["name"]
            if text.strip() == "-":
                (mp.get("live_names") or {}).pop(orig, None)
            else:
                nm = multi_clean_custom_name(text)
                if len(nm) < 2:
                    send_message(chat_id, render_body_text(f"{PEM['no']} Invalid name! Letters/numbers only (min 2), e.g. <code>WhatsApp 2</code>."), reply_markup=get_cancel_kb())
                    return
                mp.setdefault("live_names", {})[orig] = nm
            save_db()
            delete_message(chat_id, msg["message_id"])
            del user_states[chat_id]; del temp_data[chat_id]
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"mpls|{pid}|{si}|0", "id": "internal"})
            return

        elif state == "wait_mp_srv_name" and text:
            clean_srv = re.sub(r'[^A-Za-z0-9 ]+', '', text).strip()
            if len(clean_srv) < 2:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid service name! Letters/numbers only, e.g. <code>WhatsApp</code>."), reply_markup=get_cancel_kb())
                return
            pid, msg_id = temp_data[chat_id]["pid"], temp_data[chat_id]["msg_id"]
            multi_store(pid).setdefault(clean_srv, {})
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"mps|{pid}", "id": "internal"})
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_mp_cnt_name" and text:
            clean_cnt = re.sub(r'[^A-Za-z ]+', '', text).strip()
            if len(clean_cnt) < 3:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid country name! Full country name in letters only (min 3 letters), e.g. <code>India</code>."), reply_markup=get_cancel_kb())
                return
            pid, srv, msg_id = temp_data[chat_id]["pid"], temp_data[chat_id]["srv"], temp_data[chat_id]["msg_id"]
            multi_store(pid).setdefault(srv, {}).setdefault(clean_cnt.title(), [])
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"mpsv|{pid}|{srv}", "id": "internal"})
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_mp_range" and text:
            pid, srv, cnt, msg_id = temp_data[chat_id]["pid"], temp_data[chat_id]["srv"], temp_data[chat_id]["cnt"], temp_data[chat_id]["msg_id"]
            if not multi_add_range(pid, srv, cnt, text):
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid range! Use letters/digits only, e.g. <code>88017</code> or <code>91981XXX</code>."), reply_markup=get_cancel_kb())
                return
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"mpcn|{pid}|{srv}|{cnt}", "id": "internal"})
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_mp_range_auto" and text:
            pid, srv, msg_id = temp_data[chat_id]["pid"], temp_data[chat_id]["srv"], temp_data[chat_id]["msg_id"]
            new_range = multi_clean_range(text)
            digits = re.sub(r"\D", "", new_range)
            if not new_range or not digits:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid range! It must contain digits, e.g. <code>88017</code> or <code>91981XXX</code>."), reply_markup=get_cancel_kb())
                return
            _, iso = get_flag_and_code("+" + digits)
            detected = _country_name_from_iso(iso) if iso and iso != "XX" else None
            delete_message(chat_id, msg["message_id"])
            if not detected:
                user_states[chat_id] = "wait_mp_range_cnt"
                temp_data[chat_id] = {"msg_id": msg_id, "pid": pid, "srv": srv, "new_range": new_range}
                edit_message(chat_id, msg_id, render_body_text(f"📍 Country could not be detected for <code>{html.escape(new_range)}</code>.\nSend the <b>Country Name</b> (e.g. India):"), reply_markup=get_cancel_kb())
                return
            cnt = detected.title()
            multi_add_range(pid, srv, cnt, new_range)
            save_db()
            del user_states[chat_id]; del temp_data[chat_id]
            send_message(chat_id, render_body_text(f"{PEM['ok']} Detected {_format_country_display(cnt)} - range <code>{html.escape(new_range)}</code> added!"))
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"mpsv|{pid}|{srv}", "id": "internal"})
            return

        elif state == "wait_mp_range_cnt" and text:
            clean_cnt = re.sub(r'[^A-Za-z ]+', '', text).strip()
            if len(clean_cnt) < 3:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid country name! Letters only (min 3), e.g. <code>India</code>."), reply_markup=get_cancel_kb())
                return
            td = temp_data[chat_id]
            pid, srv, msg_id, new_range = td["pid"], td["srv"], td["msg_id"], td["new_range"]
            multi_add_range(pid, srv, clean_cnt.title(), new_range)
            save_db()
            delete_message(chat_id, msg["message_id"])
            del user_states[chat_id]; del temp_data[chat_id]
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"mpsv|{pid}|{srv}", "id": "internal"})
            return

        elif state == "wait_for_panel_name" and text:
            p_name = text.strip()
            t_key = temp_data[chat_id].get("add_type", "api")
            msg_id = temp_data[chat_id]["msg_id"]
            delete_message(chat_id, msg["message_id"])
            
            if t_key == "logc":
                user_states[chat_id] = "wait_for_cpanel_url"
                temp_data[chat_id] = {"msg_id": msg_id, "p_data": {
                    "name": p_name, "type": "Auto Captcha Panel", "status": "ON", "records": 0, "login_status": "⏳ Pending First Login"
                }}
                edit_message(chat_id, msg_id, render_body_text("1️⃣ <b>Login URL</b>\n➡️ Enter Panel Login Link:"), reply_markup=get_cancel_kb())
                return
            elif str(t_key).startswith("multi"):
                _preset = str(t_key).split(":", 1)[1] if ":" in str(t_key) else "custom"
                bot_settings["panels"].append(multi_new_panel(p_name, _preset))
                save_db()
                handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_multi_panels", "id": "internal"})
                if chat_id in user_states: del user_states[chat_id]
                if chat_id in temp_data: del temp_data[chat_id]
                return
            elif t_key == "voltx":
                bot_settings["panels"].append({
                    "name": p_name, "type": "VoltX Panel", "status": "OFF",
                    "base_url": "", "api_key": "", "getnum_url": "", "getmsg_url": "", "traffic_url": "",
                    "lastSeenGetnumIds": []
                })
                save_db()
                handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_voltx_panels", "id": "internal"})
                if chat_id in user_states: del user_states[chat_id]
                if chat_id in temp_data: del temp_data[chat_id]
                return
            elif t_key == "yehub":
                # 🌟 YEHUB/YESMS — VoltX থেকে সম্পূর্ণ আলাদা, নিজের api_key/URL/services/OTP-dedup ইতিহাস
                bot_settings["panels"].append({
                    "name": p_name, "type": "YEHUB Panel", "status": "OFF",
                    "api_key": "", "getnum_url": "https://yesms.online/api/user_numbers",
                    "otp_url": "https://yesms.online/api/user_numbers", "allocate_url": "https://yesms.online/api/allocate_number",
                    "records": 0, "lastSeenGetnumIds": []
                })
                save_db()
                handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_yehub_panels", "id": "internal"})
                if chat_id in user_states: del user_states[chat_id]
                if chat_id in temp_data: del temp_data[chat_id]
                return
            else:
                bot_settings["panels"].append({
                    "name": p_name, "type": "API Panel", "status": "OFF", "api_url": "", "token": "", "records": 0, "needs_warmup": True
                })
                save_db()
                handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_api_panels", "id": "internal"})
                if chat_id in user_states: del user_states[chat_id]
                if chat_id in temp_data: del temp_data[chat_id]
                return

        elif state == "wait_for_p_api" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["api_url"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Token:</b> <code>{p.get('token', 'None')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_p_tok" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["token"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Token:</b> <code>{p.get('token', 'None')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_p_fapi" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["full_api_url"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Full API URL:</b> <code>{p.get('full_api_url', 'None')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_p_rec" and text:
            if text.isdigit():
                idx = temp_data[chat_id]["p_idx"]
                bot_settings["panels"][idx]["records"] = int(text)
                save_db()
                delete_message(chat_id, msg["message_id"])
                p = bot_settings["panels"][idx]
                
                ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Token:</b> <code>{p.get('token', 'None')}</code>"
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            else:
                send_message(chat_id, render_body_text("❌ Please enter a valid number! Try again."), reply_markup=get_cancel_kb())
            del user_states[chat_id]
            del temp_data[chat_id]
            return


        # ==========================================
        # 🌟 VoltX Panel Edit State Handlers
        # ==========================================
        elif state == "wait_for_voltx_base_url" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["base_url"] = text.strip().rstrip("/")
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            api_key_m = (p.get("api_key","")[:4]+"****"+p.get("api_key","")[-4:]) if len(p.get("api_key",""))>8 else p.get("api_key","None")
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status']=='ON' else '🔴 Stopped'}\n<b>Base URL:</b> <code>{p.get('base_url','None')}</code>\n<b>API Key:</b> <code>{api_key_m}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_for_voltx_api_key" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["api_key"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            api_key_m = (p.get("api_key","")[:4]+"****"+p.get("api_key","")[-4:]) if len(p.get("api_key",""))>8 else p.get("api_key","None")
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status']=='ON' else '🔴 Stopped'}\n<b>Base URL:</b> <code>{p.get('base_url','None')}</code>\n<b>API Key:</b> <code>{api_key_m}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_for_voltx_getnum_url" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["getnum_url"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>GetNum URL:</b> <code>{p.get('getnum_url','Auto')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_for_voltx_getmsg_url" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["getmsg_url"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>GetMsg URL:</b> <code>{p.get('getmsg_url','Auto')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_for_voltx_traffic_url" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["traffic_url"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Traffic URL:</b> <code>{p.get('traffic_url','Auto')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]; del temp_data[chat_id]
            return

        # 🌟 YEHUB/YESMS Panel State Handlers
        elif state == "wait_for_yehub_api_key" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["api_key"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            masked = (p["api_key"][:4] + "****" + p["api_key"][-4:]) if len(p["api_key"]) > 8 else "****"
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>API Key:</b> <code>{masked}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_for_yehub_getnum_url" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["getnum_url"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Get Number URL:</b> <code>{p.get('getnum_url','')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_for_yehub_otp_url" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["otp_url"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Get OTP URL:</b> <code>{p.get('otp_url','')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_for_yehub_allocate_url" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["allocate_url"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Allocate URL:</b> <code>{p.get('allocate_url','')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_for_yehub_records" and text:
            idx = temp_data[chat_id]["p_idx"]
            try:
                bot_settings["panels"][idx]["records"] = int(text.strip())
                save_db()
                delete_message(chat_id, msg["message_id"])
                p = bot_settings["panels"][idx]
                rec_txt = "All (Unlimited)" if p["records"] == 0 else str(p["records"])
                ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Records:</b> {rec_txt}"
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
                del user_states[chat_id]; del temp_data[chat_id]
            except ValueError:
                send_message(chat_id, render_body_text(f"{PEM['no']} Please send a valid number (e.g. 10, or 0 for unlimited)."), reply_markup=get_cancel_kb())
            return

        # 🌟 VoltX Services State Handlers
        elif state == "wait_vx_srv_name" and text:
            clean_srv = re.sub(r'[^A-Za-z0-9 ]+', '', text).strip()
            if len(clean_srv) < 2:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid service name! Letters/numbers only, e.g. <code>WhatsApp</code>."), reply_markup=get_cancel_kb())
                return
            srv = clean_srv
            msg_id = temp_data[chat_id]["msg_id"]
            if "voltx_services" not in bot_settings: bot_settings["voltx_services"] = {}
            if srv not in bot_settings["voltx_services"]: bot_settings["voltx_services"][srv] = {}
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_vx_srv", "id": "internal"})
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_vx_cnt_name" and text:
            clean_cnt = re.sub(r'[^A-Za-z ]+', '', text).strip()
            if len(clean_cnt) < 3:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid country name! Full country name in letters only (min 3 letters), e.g. <code>India</code>."), reply_markup=get_cancel_kb())
                return
            srv = temp_data[chat_id]["srv"]
            msg_id = temp_data[chat_id]["msg_id"]
            cnt = clean_cnt.title()
            if cnt not in bot_settings["voltx_services"][srv]:
                bot_settings["voltx_services"][srv][cnt] = []
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"vx_srv|||{srv}", "id": "internal"})
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_vx_addr" and text:
            srv = temp_data[chat_id]["srv"]
            cnt = temp_data[chat_id]["cnt"]
            msg_id = temp_data[chat_id]["msg_id"]
            new_range = text.strip()
            if new_range not in bot_settings["voltx_services"][srv][cnt]:
                bot_settings["voltx_services"][srv][cnt].append(new_range)
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"vx_cnt|||{srv}|||{cnt}", "id": "internal"})
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_vx_range_auto" and text:
            srv = temp_data[chat_id]["srv"]
            msg_id = temp_data[chat_id]["msg_id"]
            new_range = text.strip()
            probe_num = new_range if new_range.startswith('+') else f'+{new_range}'
            _, iso = get_flag_and_code(probe_num)
            detected_country = _country_name_from_iso(iso) if iso and iso != "XX" else None
            detected_country = detected_country.title() if detected_country else None

            delete_message(chat_id, msg["message_id"])
            if not detected_country:
                _ask_range_country("vx", srv, new_range.lstrip("+"), chat_id, msg_id)   # 📍 detect না হলে country বেছে নেওয়ার সুযোগ
                return

            if "voltx_services" not in bot_settings: bot_settings["voltx_services"] = {}
            bot_settings["voltx_services"].setdefault(srv, {})
            bot_settings["voltx_services"][srv].setdefault(detected_country, [])
            clean_range = new_range.lstrip('+')
            if clean_range not in bot_settings["voltx_services"][srv][detected_country]:
                bot_settings["voltx_services"][srv][detected_country].append(clean_range)
            save_db()
            if chat_id in user_states: del user_states[chat_id]
            if chat_id in temp_data: del temp_data[chat_id]
            send_message(chat_id, render_body_text(f"{PEM['ok']} Detected {_format_country_display(detected_country)} — range <code>{html.escape(clean_range)}</code> added!"))
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"vx_srv|||{srv}", "id": "internal"})
            return

        # 🌟 YEHUB/YESMS Service Management — text-input states
        elif state == "wait_yehub_srv_name" and text:
            clean_srv = re.sub(r'[^A-Za-z0-9 ]+', '', text).strip()
            if len(clean_srv) < 2:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid service name! Letters/numbers only, e.g. <code>WhatsApp</code>."), reply_markup=get_cancel_kb())
                return
            srv = clean_srv
            msg_id = temp_data[chat_id]["msg_id"]
            bot_settings.setdefault("yehub_services", {})
            bot_settings["yehub_services"].setdefault(srv, {})
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_yehub_srv", "id": "internal"})
            del user_states[chat_id]; del temp_data[chat_id]
            return

        elif state == "wait_yehub_cnt_name" and text:
            clean_cnt = re.sub(r'[^A-Za-z ]+', '', text).strip()
            if len(clean_cnt) < 3:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid country name! Full country name in letters only (min 3 letters), e.g. <code>India</code>."), reply_markup=get_cancel_kb())
                return
            srv = temp_data[chat_id]["srv"]
            msg_id = temp_data[chat_id]["msg_id"]
            cnt = clean_cnt.title()
            # 🌟 দেশ ঠিক হলো, পরের ধাপে Range ID জিজ্ঞেস করা হবে (এখনো সেভ হচ্ছে না)
            user_states[chat_id] = "wait_yehub_range_id"
            temp_data[chat_id] = {"msg_id": msg_id, "srv": srv, "cnt": cnt}
            delete_message(chat_id, msg["message_id"])
            send_message(chat_id, render_body_text(f"📝 এখন <b>{srv} → {cnt}</b>-এর জন্য <b>Range ID</b> পাঠান:\n<i>Example: 123456</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"yehub_srv|||{srv}", "style": "danger"}]]})
            return

        elif state == "wait_yehub_cnt_auto" and text:
            srv = temp_data[chat_id]["srv"]
            msg_id = temp_data[chat_id]["msg_id"]
            probe_num = text.strip() if text.strip().startswith('+') else f'+{text.strip()}'
            _, iso = get_flag_and_code(probe_num)
            detected_country = _country_name_from_iso(iso) if iso and iso != "XX" else None
            detected_country = detected_country.title() if detected_country else None
            delete_message(chat_id, msg["message_id"])
            if not detected_country:
                send_message(chat_id, render_body_text(f"{PEM['no']} Couldn't detect a country from <code>{html.escape(text.strip())}</code>. Please try a fuller number, or use 'Add Country Manually' instead."), reply_markup=get_cancel_kb())
                return
            user_states[chat_id] = "wait_yehub_range_id"
            temp_data[chat_id] = {"msg_id": msg_id, "srv": srv, "cnt": detected_country}
            send_message(chat_id, render_body_text(f"{PEM['ok']} Detected {_format_country_display(detected_country)}!\n\n📝 এখন <b>Range ID</b> পাঠান:\n<i>Example: 123456</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"yehub_srv|||{srv}", "style": "danger"}]]})
            return

        elif state == "wait_yehub_range_id" and text:
            srv = temp_data[chat_id]["srv"]
            cnt = temp_data[chat_id]["cnt"]
            msg_id = temp_data[chat_id]["msg_id"]
            range_id = text.strip()
            if not range_id:
                send_message(chat_id, render_body_text(f"{PEM['no']} Range ID খালি রাখা যাবে না!"), reply_markup=get_cancel_kb())
                return
            bot_settings.setdefault("yehub_services", {}).setdefault(srv, {})
            existing = bot_settings["yehub_services"][srv].get(cnt, {})
            _old_primary = existing.get("range_id")
            _extras = [x for x in (existing.get("range_ids") or []) if x != _old_primary and x != range_id]  # 🖥 Console-এ যোগ করা অতিরিক্ত range রেখে দেওয়া হয়
            bot_settings["yehub_services"][srv][cnt] = {"range_id": range_id, "enabled": existing.get("enabled", True)}
            if _extras: bot_settings["yehub_services"][srv][cnt]["range_ids"] = _extras
            save_db()
            delete_message(chat_id, msg["message_id"])
            if chat_id in user_states: del user_states[chat_id]
            if chat_id in temp_data: del temp_data[chat_id]
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"yehub_cnt|||{srv}|||{cnt}", "id": "internal"})
            return

        elif state == "wait_yehub_addr" and text:
            srv, cnt, msg_id = temp_data[chat_id]["srv"], temp_data[chat_id]["cnt"], temp_data[chat_id]["msg_id"]
            rid = text.strip()
            delete_message(chat_id, msg["message_id"])
            if not re.fullmatch(r"[A-Za-z0-9_\-.:]{1,60}", rid):
                send_message(chat_id, render_body_text(f"{PEM['no']} Range ID ঠিক নেই (space/বিশেষ চিহ্ন ছাড়া, সর্বোচ্চ ৬০ অক্ষর)।"), reply_markup=get_cancel_kb())
                return
            res = add_range_to("yh", srv, cnt, rid)
            user_states.pop(chat_id, None); temp_data.pop(chat_id, None)
            send_message(chat_id, render_body_text(f"{PEM['ok']} Range <code>{html.escape(rid)}</code> যোগ হয়েছে!" if res == "added" else f"ℹ️ Range <code>{html.escape(rid)}</code> আগে থেকেই আছে।"))
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"yehub_cnt|||{srv}|||{cnt}", "id": "internal"})
            return

        elif state == "wait_yehub_rng_new" and text:
            srv, msg_id = temp_data[chat_id]["srv"], temp_data[chat_id]["msg_id"]
            rid = text.strip()
            delete_message(chat_id, msg["message_id"])
            if not re.fullmatch(r"[A-Za-z0-9_\-.:]{1,60}", rid):
                send_message(chat_id, render_body_text(f"{PEM['no']} Range ID ঠিক নেই (space/বিশেষ চিহ্ন ছাড়া, সর্বোচ্চ ৬০ অক্ষর)।"), reply_markup=get_cancel_kb())
                return
            _ask_range_country("yh", srv, rid, chat_id, msg_id)
            return

        elif state == "wait_rp_newcnt" and text:
            pend = temp_data.get(chat_id, {}).get("rp")
            delete_message(chat_id, msg["message_id"])
            clean_cnt = re.sub(r'[^A-Za-z ]+', '', text).strip()
            if not pend or len(clean_cnt) < 3:
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid country name! Full country name in letters only (min 3 letters), e.g. <code>Bangladesh</code>."), reply_markup=get_cancel_kb())
                return
            store, srv, rng, msg_id = pend["store"], pend["srv"], pend["range"], temp_data[chat_id]["msg_id"]
            res = add_range_to(store, srv, clean_cnt.title(), rng)
            user_states.pop(chat_id, None); temp_data.pop(chat_id, None)
            send_message(chat_id, render_body_text(f"{PEM['ok']} {clean_cnt.title()} · <code>{html.escape(rng)}</code> যোগ হয়েছে!" if res == "added" else f"ℹ️ <code>{html.escape(rng)}</code> আগে থেকেই আছে।"))
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": {"nx": f"nx_srv|||{srv}", "vx": f"vx_srv|||{srv}", "yh": f"yehub_srv|||{srv}"}[store], "id": "internal"})
            return

        elif state == "set_abhi":
            msg_id = temp_data[chat_id]["msg_id"]
            key = temp_data[chat_id]["key"]
            try:
                if key in ["min_withdraw", "otp_reward", "refer_reward"]: bot_settings[key] = float(text)
                elif key in ["cooldown", "num_req", "num_share"]: bot_settings[key] = int(text)
                elif key == "number_owner_ttl": bot_settings[key] = max(1, min(1440, int(text)))   # minutes
                elif key == "traffic_minutes": bot_settings[key] = max(1, min(60, int(text)))      # minutes (Live Traffic window)
                elif key == "traffic_rows": bot_settings[key] = max(1, min(20, int(text)))         # Style 2 rows
                else: bot_settings[key] = text
                save_db()
                delete_message(chat_id, msg["message_id"])
                edit_message(chat_id, msg_id, render_body_text("🕹 <b>ARIYAN CONTROL PANEL</b>"), reply_markup=abhi_control_keyboard())
            except:
                delete_message(chat_id, msg["message_id"])
                edit_message(chat_id, msg_id, render_body_text("🕹 <b>ARIYAN CONTROL PANEL</b>\n\n❌ Invalid value!"), reply_markup=abhi_control_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_currency" and text:
            new_currency = text.strip()
            bot_settings["currency"] = new_currency
            save_db()
            delete_message(chat_id, msg["message_id"])
            send_message(chat_id, render_body_text(f"{PEM['ok']} Currency updated to <b>{html.escape(new_currency)}</b>!"), reply_markup=system_settings_keyboard())
            if chat_id in user_states: del user_states[chat_id]
            return

        elif state == "wait_for_country_reward" and text:
            service = temp_data.get(chat_id, {}).get("service")
            country = temp_data.get(chat_id, {}).get("country")
            msg_id_cr = temp_data.get(chat_id, {}).get("msg_id")
            delete_message(chat_id, msg["message_id"])
            try:
                new_val = float(text.strip())
                key = f"{_norm_key(service)}|{_norm_key(country)}"
                bot_settings.setdefault("service_country_rewards", {})[key] = new_val
                save_db()
                if chat_id in user_states: del user_states[chat_id]
                if chat_id in temp_data: del temp_data[chat_id]
                handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id_cr}, "data": f"cr_svc|||{service}", "id": "internal"})
            except (ValueError, TypeError):
                send_message(chat_id, render_body_text(f"{PEM['no']} Invalid value! Please send a number like <code>0.15</code>."))
            return

        elif state == "wait_for_search" and text:
            query = text.strip().replace("+", "")
            if not query.isdigit() or len(query) < 3 or len(query) > 9:
                send_message(chat_id, render_body_text("❌ Please enter a valid 3 to 9 digit number!"))
                return
                
            wait_msg = send_message(chat_id, render_body_text("⌛ <i>Processing... Finding Number...</i>"))
            wait_msg_id = wait_msg.get("result", {}).get("message_id")
            
            # 🌟 1. First search number from Local (for any country)
            found_indices = []
            for b_id, b_data in number_batches.items():
                for idx, n_obj in enumerate(b_data["numbers"]):
                    if n_obj["num"].replace("+", "").startswith(query) and chat_id not in n_obj.get("used_by", []) and n_obj.get("shares", 0) < bot_settings.get("num_share", 1):
                        found_indices.append((b_id, idx))

            # Recycle: if no available numbers, reset all matching numbers and re-search
            if not found_indices and bot_settings.get("recycle_numbers", False):
                has_matching = False
                for b_id, b_data in number_batches.items():
                    for n_obj in b_data["numbers"]:
                        if n_obj["num"].replace("+", "").startswith(query):
                            has_matching = True
                            n_obj["shares"] = 0
                            n_obj["used_by"] = []
                if has_matching:
                    for b_id, b_data in number_batches.items():
                        for idx, n_obj in enumerate(b_data["numbers"]):
                            if n_obj["num"].replace("+", "").startswith(query):
                                found_indices.append((b_id, idx))

            fetched_nums = []
            if not found_indices:
                # 🌟 2. If not found in Local, then check if can get from Nexa
                allowed_countries = bot_settings.get("search_countries", [])
                
                is_nexa_allowed = False
                if not allowed_countries:
                    is_nexa_allowed = True
                elif any(query.startswith(c) for c in allowed_countries):
                    is_nexa_allowed = True
                    
                if not is_nexa_allowed:
                    if wait_msg_id: delete_message(chat_id, wait_msg_id)
                    send_message(chat_id, render_body_text("❌ number out of stock!"), reply_markup=main_menu(chat_id))
                    del user_states[chat_id]
                    return
                    
                if wait_msg_id: edit_message(chat_id, wait_msg_id, render_body_text("⌛ <i>Processing... Finding Number via API...</i>"))
                
                nexa_found = False
                nexa_keys = bot_settings.get("nexa_keys", [])
                
                t_len = 12
                if query.startswith("880"): t_len = 13
                elif query.startswith("1") and len(query) < 12: t_len = 11
                
                search_range = query + ("X" * (t_len - len(query))) if len(query) < t_len else query
                
                for _ in range(get_num_req("nexa")):
                    for api_key in nexa_keys:
                        try:
                            headers = {"X-API-Key": api_key}
                            res = requests.post(f"{NEXA_BASE_URL}/api/v1/numbers/get", json={"range": search_range, "format": "normal"}, headers=headers, timeout=10)
                            data = res.json()
                            if data.get("success") and data.get("number"):
                                num_str = str(data["number"]).replace("+", "")
                                number_id = data.get("number_id")
                                fetched_nums.append(num_str)
                                nexa_assigned_numbers[num_str] = chat_id 
                                nexa_found = True
                                global total_assigned_stats
                                total_assigned_stats += 1
                                if number_id:
                                    threading.Thread(target=poll_otp_with_status, args=(number_id, num_str, chat_id, api_key), daemon=True).start()
                                break
                        except: continue
                        
                if not nexa_found:
                    if wait_msg_id: delete_message(chat_id, wait_msg_id)
                    send_message(chat_id, render_body_text("❌ Number out of stock!"), reply_markup=main_menu(chat_id))
                    del user_states[chat_id]
                    return
                save_db()
            else:
                random.shuffle(found_indices)
                for b_id, idx in found_indices:
                    if len(fetched_nums) >= bot_settings.get("num_req", 1): break
                    n_obj = number_batches[b_id]["numbers"][idx]
                    num_str = n_obj["num"]
                    record_number_source(num_str, number_batches[b_id]["service"], number_batches[b_id]["country"])
                    
                    fetched_nums.append(num_str)
                    
                    n_obj["shares"] += 1
                    n_obj["used_by"].append(chat_id)
                    total_assigned_stats += 1
                    
                    if n_obj["shares"] >= bot_settings.get("num_share", 1):
                        if num_str not in used_numbers_list:
                            used_numbers_list.append(num_str)
                save_db()
                
            if wait_msg_id: edit_message(chat_id, wait_msg_id, render_body_text("✅ Number Found!"))
            kb = []
            flags_db = bot_settings.get("premium_flags", {})
            for num in fetched_nums:
                _, iso = get_flag_and_code(num)
                display_num = f"+{num}" if not num.startswith("+") else num
                
                emoji_id = "5780471598922337683" # Default Flag
                flag_char = "🌍"
                for flag_code, flag_data in flags_db.items():
                    if iso == flag_data.get("iso"):
                        if str(flag_data.get("id", "")).isdigit(): emoji_id = flag_data["id"]
                        flag_char = flag_data.get("char", "🌍")
                        break
                kb.append([{"text": f"{flag_char} {display_num}", "icon_custom_emoji_id": emoji_id, "copy_text": {"text": display_num}, "style": "primary"}])
                
            kb.append([{"text": "🔄 Change Number", "icon_custom_emoji_id": "5420155432272438703", "callback_data": f"c_n_s_{query}", "style": "primary"},
                       {"text": "📢 OTP Group", "icon_custom_emoji_id": "5190447043545438788", "url": bot_settings["otp_link"], "style": "primary"}])
            
            c_btns = bot_settings["custom_messages"].get("search_number", {}).get("buttons", [])
            for c_b in c_btns: 
                b_copy = c_b.copy()
                if "style" not in b_copy: b_copy["style"] = "primary"
                kb.append([b_copy])
            
            if wait_msg_id:
                edit_message(chat_id, wait_msg_id, render_body_text("╔═══════════════╗\n║ 💬 Waiting For SMS...\n╚═══════════════╝"), reply_markup={"inline_keyboard": kb})
                add_active_session(chat_id, wait_msg_id, fetched_nums)
            else:
                msg_res = send_message(chat_id, render_body_text("╔═══════════════╗\n║ 💬 Waiting For SMS...\n╚═══════════════╝"), reply_markup={"inline_keyboard": kb})
                if msg_res and "result" in msg_res:
                    add_active_session(chat_id, msg_res["result"]["message_id"], fetched_nums)
            return
            
        elif state == "wait_for_withdraw_amount" and text:
            msg_id_to_edit = temp_data[chat_id].get("msg_id")
            try:
                amount = float(text.strip())
                bal = temp_data[chat_id]["balance"]
                min_w = bot_settings['min_withdraw']
                
                if amount < min_w:
                    if msg_id_to_edit: edit_message(chat_id, msg_id_to_edit, render_body_text(f"❌ Minimum withdrawal is {min_w} {get_currency()}!\n💰 Balance: {bal} {get_currency()}\n\n📝 Enter again:"), reply_markup=get_cancel_kb())
                    return
                if amount > bal:
                    if msg_id_to_edit: edit_message(chat_id, msg_id_to_edit, render_body_text(f"❌ You don't have enough balance!\n💰 Balance: {bal} {get_currency()}\n\n📝 Enter again:"), reply_markup=get_cancel_kb())
                    return
                    
                temp_data[chat_id]["amount"] = amount
                user_states[chat_id] = "wait_for_withdraw_number"
                if msg_id_to_edit:
                    method_name = temp_data[chat_id]['method']
                    field_hint = "wallet address" if ("usdt" in method_name.lower() or "binance" in method_name.lower()) else "number"
                    edit_message(chat_id, msg_id_to_edit, render_body_text(f"📝 Enter your {method_name} {field_hint}:"), reply_markup=get_cancel_kb())
            except ValueError:
                if msg_id_to_edit: edit_message(chat_id, msg_id_to_edit, render_body_text("❌ Invalid amount! Please enter a valid number."), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_wallet_addr":
            msg_id_to_edit = temp_data.get(chat_id, {}).get("msg_id")
            _update_local_user(chat_id, {"wallet_address": text.strip()})
            if chat_id in user_states: del user_states[chat_id]
            if chat_id in temp_data: del temp_data[chat_id]
            delete_message(chat_id, msg["message_id"])
            success_txt = render_body_text(f"{PEM.get('ok','✅')} <b>Wallet address সেভ হয়েছে!</b>\n<code>{html.escape(text.strip())}</code>")
            if msg_id_to_edit:
                edit_message(chat_id, msg_id_to_edit, success_txt, reply_markup={"inline_keyboard": [[{"text": "❌ Close", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "close_msg", "style": "danger"}]]})
            else:
                send_message(chat_id, success_txt)
            return

        elif state == "wait_for_2fa_key":
            msg_id_to_edit = temp_data[chat_id].get("msg_id")
            if not msg_id_to_edit:
                send_message(chat_id, render_body_text("❌ Error: Message not found. Try again."))
                del user_states[chat_id]
                return

            try:
                secret = text.strip().replace(" ", "")
                totp = pyotp.TOTP(secret)
                code = totp.now()
                remaining_time = 30 - (int(time.time()) % 30)
                
                success_txt = (
                    f"━━━━━━━━━━━━━━━\n"
                    f"《 🔐 <b>2FA CODE</b> 》\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"🔐 <b>CODE:</b> <code>{code}</code>\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"🕓 <b>EXPIRES IN:</b> {remaining_time}s\n"
                    f"━━━━━━━━━━━━━━━"
                )
                kb = [[{"text": f"Click to copy {code}", "icon_custom_emoji_id": "5353022963132174959", "copy_text": {"text": code}}],
                      [{"text": "Refresh", "icon_custom_emoji_id": "5420155432272438703", "callback_data": f"ref_2fa_{secret}", "style": "success"},
                       {"text": "New Code", "icon_custom_emoji_id": "5352552689983067014", "callback_data": "gen_2fa", "style": "primary"}],
                      [{"text": "❌ Close", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "close_msg", "style": "danger"}]]
                edit_message(chat_id, msg_id_to_edit, render_body_text(success_txt), reply_markup={"inline_keyboard": kb})
            except:
                error_txt = "━━━━━━━━━━━━━━━\n《 ❌ <b>INVALID KEY</b> 》\n━━━━━━━━━━━━━━━\n⚠️ Invalid 2FA secret key! Please check and try again.\n━━━━━━━━━━━━━━━"
                cancel_kb = {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_2fa", "style": "danger"}]]}
                if msg_id_to_edit: edit_message(chat_id, msg_id_to_edit, render_body_text(error_txt), reply_markup=cancel_kb)
            return

        elif state == "wait_for_withdraw_number":
            msg_id_to_edit = temp_data[chat_id].get("msg_id")
            
            method = temp_data[chat_id]["method"]
            amount = temp_data[chat_id]["amount"]
            number = text
            req_id = f"W_{str(uuid.uuid4())[:6].upper()}"
            
            first_name = msg.get("from", {}).get("first_name", "User")
            last_name = msg.get("from", {}).get("last_name", "")
            full_name = f"{first_name} {last_name}".strip()
            
            update_balance(chat_id, -amount)
            pending_withdrawals[req_id] = {"user_id": chat_id, "amount": amount, "method": method, "number": number, "full_name": full_name}
            
            # Save withdrawal to local DB
            _save_local_withdrawal(req_id, {"user_id": str(chat_id), "amount": amount, "method": method, "status": "pending", "number": number, "full_name": full_name})  # 🖥 number/full_name এখন DB-তেও থাকে, যাতে বট restart হলেও Staff Console থেকে Approve/Reject করা যায়
                
            admin_msg = f"🎙 <b>NEW WITHDRAWAL REQUEST</b>\n\n👤 <b>USER:</b> <a href='tg://user?id={chat_id}'>{full_name}</a>\n💳 <b>WITHDRAWAL:</b> {amount} {get_currency()}\n🍏 <b>NUMBER:</b> <code>{number}</code>\n🏦 <b>METHOD:</b> {method}\n\n🧾 <b>REQ ID:</b> {req_id}\n👨‍⚖️ <b>PROCESSED BY ADMIN</b>"
            wd_kb = {"inline_keyboard": [[{"text": "APPROVE", "icon_custom_emoji_id": "5352694861990501856", "callback_data": f"wapp_{req_id}", "style": "primary"}, {"text": "REJECT", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"wrej_{req_id}", "style": "primary"}]]}
            rendered_admin_msg = render_body_text(admin_msg)
            # Track all sent message IDs for later editing on approve/reject
            sent_messages = []  # list of {"chat_id": ..., "message_id": ...}
            # Send to withdrawal group
            if bot_settings.get("w_group"):
                try:
                    res = send_message(bot_settings["w_group"], rendered_admin_msg, reply_markup=wd_kb)
                    if res.get("ok") and res.get("result"):
                        sent_messages.append({"chat_id": bot_settings["w_group"], "message_id": res["result"]["message_id"]})
                    else:
                        for adm_id in bot_settings.get("admins", []):
                            try: send_message(adm_id, render_body_text(f"⚠️ W.GROUP ({bot_settings['w_group']}) mein message send fail hua! Group ID check karein."))
                            except: pass
                except: pass
            # Send DM to each admin
            for adm_id in bot_settings.get("admins", []):
                if adm_id != chat_id:
                    try:
                        res = send_message(adm_id, rendered_admin_msg, reply_markup=wd_kb)
                        if res.get("ok") and res.get("result"):
                            sent_messages.append({"chat_id": adm_id, "message_id": res["result"]["message_id"]})
                    except: pass
            pending_withdrawals[req_id]["sent_messages"] = sent_messages
            
            kb = {"inline_keyboard": [[{"text": "❌ Close", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "close_msg", "style": "danger"}]]}
            success_text = f"{PEM['ok']} Your withdrawal request has been submitted!\n\n🧾 <b>Req ID:</b> {req_id}\n💰 <b>Amount:</b> {amount} {get_currency()}\n🏦 <b>Method:</b> {method}\n📱 <b>Address/Number:</b> <code>{number}</code>"
            
            if msg_id_to_edit:
                edit_message(chat_id, msg_id_to_edit, render_body_text(success_text), reply_markup=kb)
            else:
                send_message(chat_id, render_body_text(success_text), reply_markup=kb)
                
            del user_states[chat_id]
            del temp_data[chat_id]
            return

    # --- Regular Commands ---
    if text.startswith("/start"):
        get_user(chat_id)
        
        # --- PROCESS PENDING REFERRAL ---
        u_data = _get_local_user(chat_id)
        if u_data.get("referred_by") and not u_data.get("ref_paid"):
            inviter = u_data["referred_by"]
            _update_local_user(chat_id, {"ref_paid": True})
            reward = bot_settings.get("refer_reward", 0.2)
            update_balance(inviter, reward)
            _increment_local_user(inviter, "refer_income", reward)
            _increment_local_user(inviter, "total_refers", 1)
            ref_msg = (
                f"{PEM['gift']} <b>New Referral !</b>\n"
                f"------------------\n"
                f"🔥 <b>You Received {reward} {get_currency()}</b>\n"
                f"------------------\n"
                f"{PEM['user']} <b>From User ID:</b> <code>{chat_id}</code>"
            )
            send_message(inviter, render_body_text(ref_msg))

        c_msg = bot_settings["custom_messages"].get("start", {})
        txt = render_body_text(c_msg.get("text", f"{PEM['hi']} Welcome!"))
        kb = []
        for b in c_msg.get("buttons", []):
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
        
        if kb:
            send_message(chat_id, txt, reply_markup={"inline_keyboard": kb})
            send_message(chat_id, render_body_text(f"{PEM['gear']} Navigation Menu:"), reply_markup=main_menu(chat_id))
        else:
            send_message(chat_id, txt, reply_markup=main_menu(chat_id))
            
    elif _norm_button_label(text) == "TRAFFIC":
        txt, markup = build_traffic_ui()
        send_message(chat_id, txt, reply_markup=markup)

    elif _norm_button_label(text) == "PROFILE":
        u_data = get_user(chat_id)
        first_name = msg.get("from", {}).get("first_name", "User")
        last_name = msg.get("from", {}).get("last_name", "")
        full_name = f"{first_name} {last_name}".strip()
        balance = round(u_data.get("balance", 0), 2)
        total_refers = u_data.get("total_refers", 0)
        refer_income = round(u_data.get("refer_income", 0), 2)
        total_otps = u_data.get("total_otps", 0)
        today_str = datetime.now().strftime("%Y-%m-%d")
        today_otps = u_data.get("today_otps", 0) if u_data.get("today_date") == today_str else 0
        wallet_addr = u_data.get("wallet_address", "")
        wallet_line = f"{wallet_addr[:10]}...{wallet_addr[-6:]}" if len(wallet_addr) > 20 else (wallet_addr if wallet_addr else "Not set")

        # Menu Design -> PROFILE (the default text is the exact original profile card)
        _tpl = ((bot_settings.get("custom_messages", {}) or {}).get("profile") or {}).get("text") or DEFAULT_CUSTOM_MESSAGES["profile"]["text"]
        txt = (_tpl.replace("{name}", html.escape(full_name)).replace("{user_id}", str(chat_id)).replace("{balance}", str(balance))
                   .replace("{currency}", str(get_currency())).replace("{total_refers}", str(total_refers)).replace("{refer_income}", str(refer_income))
                   .replace("{total_otps}", str(total_otps)).replace("{today_otps}", str(today_otps)).replace("{wallet}", str(wallet_line)))
        kb = [
            [{"text": "✏️ Set Wallet Address", "icon_custom_emoji_id": "5352694861990501856", "callback_data": "set_wallet_addr", "style": "primary"}],
            [{"text": "💸 Withdraw", "icon_custom_emoji_id": "5352585194295564660", "callback_data": "profile_withdraw", "style": "success"}],
            *cm_custom_buttons("profile"),
            [{"text": "❌ Close", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "close_msg", "style": "danger"}]
        ]
        send_message(chat_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif _norm_button_label(text) == "LEADERBOARD":
        txt = build_leaderboard_ui("today", requesting_uid=chat_id)
        kb = {"inline_keyboard": [
            [{"text": "🔄 Refresh", "icon_custom_emoji_id": "5420155432272438703", "callback_data": "lb_v_today", "style": "primary"}],
            [{"text": "📅 Today", "icon_custom_emoji_id": "5352694861990501856", "callback_data": "lb_v_today", "style": "primary"},
             {"text": "🚀 Weekly", "icon_custom_emoji_id": "5352694861990501856", "callback_data": "lb_v_weekly", "style": "success"}],
            [{"text": "🏆 All Time", "icon_custom_emoji_id": "5352694861990501856", "callback_data": "lb_v_alltime", "style": "success"}],
            *cm_custom_buttons("leaderboard"),
            [{"text": "❌ Close", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "close_msg", "style": "danger"}]
        ]}
        send_message(chat_id, txt, reply_markup=kb)

    elif _norm_button_label(text) == "REFER":
        u_data = get_user(chat_id)
        ref_link = f"https://t.me/{BOT_USERNAME}?start={chat_id}"
        c_msg = bot_settings["custom_messages"].get("refer", {})
        
        raw_txt = c_msg.get("text", f"{PEM['gift']} Refer").replace("{ref_link}", ref_link).replace("{total_ref}", str(u_data.get('total_refers', 0))).replace("{ref_reward}", str(bot_settings['refer_reward'])).replace("{currency}", get_currency())
        txt = render_body_text(raw_txt)
        
        kb = [[{"text": "COPY LINK", "icon_custom_emoji_id": "5192739271886282680", "copy_text": {"text": ref_link}}]]
        for b in c_msg.get("buttons", []): 
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
        
        send_message(chat_id, txt, reply_markup={"inline_keyboard": kb})

    elif _norm_button_label(text) == "WITHDRAWAL":
        if not bot_settings["withdraw_on"]:
            send_message(chat_id, render_body_text(f"{PEM['no']} Withdrawals are currently disabled."))
            return
        
        u_data = get_user(chat_id)
        bal = u_data.get('balance', 0.0)
        
        c_msg = bot_settings["custom_messages"].get("withdrawal", {})
        raw_txt = c_msg.get("text", "Withdrawal").replace("{bal}", str(bal)).replace("{total_otp}", str(u_data.get('total_otps', 0))).replace("{total_ref}", str(u_data.get('total_refers', 0))).replace("{min_w}", str(bot_settings['min_withdraw'])).replace("{currency}", get_currency())
        txt = render_body_text(raw_txt)
        
        kb = []
        for m in bot_settings["w_methods"]:
            kb.append([{"text": m.strip(), "icon_custom_emoji_id": "5190899075968441286", "callback_data": f"sel_wm_{m.strip()}", "style": "primary"}])
        
        for b in c_msg.get("buttons", []): 
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
        kb.append([{"text": "Cancel", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "close_msg", "style": "danger"}])
        send_message(chat_id, txt, reply_markup={"inline_keyboard": kb})

    elif _norm_button_label(text) == "ADMIN PANEL" and is_admin(chat_id):
        send_message(chat_id, get_admin_text(), reply_markup=admin_panel_keyboard())

    elif _norm_button_label(text) == "GET NUMBER":
        local_srvs = local_services_with_stock()
        nexa_srvs = set(bot_settings.get("nexa_services", {}).keys())
        voltx_srvs = set(bot_settings.get("voltx_services", {}).keys())
        yehub_srvs = set(bot_settings.get("yehub_services", {}).keys())
        all_services = local_srvs.union(nexa_srvs).union(voltx_srvs).union(yehub_srvs).union(multi_service_names())
        if not all_services:
            try:
                at_auto_import(force=True)
            except Exception as _ie:
                print(f"⚠️ auto import: {_ie}")
            all_services = local_services_with_stock().union(nexa_srvs).union(voltx_srvs).union(yehub_srvs).union(multi_service_names())
        
        if not all_services:
            send_message(chat_id, render_body_text(f"{PEM['no']} No numbers or services available!"))
            if is_admin(chat_id):
                send_message(chat_id, "🛠 <b>Admin info:</b> " + html.escape(at_diag_text()))
        else:
            c_msg = bot_settings["custom_messages"].get("get_number", {})
            txt = render_body_text(c_msg.get("text", f"{PEM['pin']} Select Service"))
            
            apps_db = bot_settings.get("premium_apps", {})
            kb = []
            for s, _hits in at_rank_services(all_services):
                emoji_id = "5352694861990501856" # Default icon
                for app_key, app_data in apps_db.items():
                    if s.upper() == app_key or s.upper() in app_key or app_key in s.upper():
                        if str(app_data.get("id", "")).isdigit():
                            emoji_id = app_data["id"]
                            break
                kb.append([{"text": f"{s}{at_tag(_hits)}", "icon_custom_emoji_id": emoji_id, "callback_data": f"g_s_{s}", "style": "primary"}])
            
            for b in c_msg.get("buttons", []): 
                b_copy = b.copy()
                if "style" not in b_copy: b_copy["style"] = "primary"
                kb.append([b_copy])
            
            _gn = send_message(chat_id, txt, reply_markup={"inline_keyboard": kb})
            try:
                at_live_register(chat_id, ((_gn or {}).get("result") or {}).get("message_id"), "svc", None, txt, {"inline_keyboard": kb})
            except Exception:
                pass

    elif _norm_button_label(text) == "SEARCH NUMBER":
        user_states[chat_id] = "wait_for_search"
        c_msg = bot_settings["custom_messages"].get("search_number", {})
        txt = render_body_text(c_msg.get("text", f"{PEM['num']} Search Number"))
        kb = [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_state", "style": "danger"}]]
        for b in c_msg.get("buttons", []): 
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
        send_message(chat_id, txt, reply_markup={"inline_keyboard": kb})

    elif _norm_button_label(text) == "2FA ONLINE":
        user_states[chat_id] = "wait_for_2fa_key"
        txt = ((bot_settings.get("custom_messages", {}) or {}).get("two_fa") or {}).get("text") or DEFAULT_CUSTOM_MESSAGES["two_fa"]["text"]
        kb = [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_2fa", "style": "danger"}]] + cm_custom_buttons("two_fa")
        res_2fa = send_message(chat_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})
        if res_2fa.get("ok"):
            temp_data[chat_id] = {"msg_id": res_2fa["result"]["message_id"]}

    elif _norm_button_label(text) in ("GET VPN PROXY", "GETVPN PROXY"):   # পুরনো নামের বাটন যাদের ফোনে আটকে আছে তারাও কাজ পাবে
        # 🛡 Reply-keyboard বাটনে সরাসরি link বসানো যায় না (Telegram এটা সমর্থন করে না) — তাই ট্যাপ করলে link-বাটন সহ মেসেজ পাঠানো হয়
        vpn_link = FIXED_VPN_LINK
        vpn_txt = ((bot_settings.get("custom_messages", {}) or {}).get("vpn_proxy") or {}).get("text") or DEFAULT_CUSTOM_MESSAGES["vpn_proxy"]["text"]
        send_message(chat_id, render_body_text(vpn_txt),
                     reply_markup={"inline_keyboard": [[{"text": "🛡 GET VPN PROXY", "url": vpn_link, "style": "primary"}]] + cm_custom_buttons("vpn_proxy")})

    elif _norm_button_label(text) == "SUPPORT":
        c_msg = bot_settings["custom_messages"].get("support", {})
        txt = render_body_text(c_msg.get("text", f"{PEM['msg']} Support"))
        if not txt.strip(): txt = render_body_text(f"{PEM['msg']} Support")
        kb = []
        for b in c_msg.get("buttons", []):
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
            
        sup_link = FIXED_SUPPORT_LINK
        if sup_link:
            kb.insert(0, [{"text": "Contact Support", "icon_custom_emoji_id": "5337302974806922068", "url": sup_link, "style": "success"}])
            
        send_message(chat_id, txt, reply_markup={"inline_keyboard": kb} if kb else None)

    elif _norm_button_label(text) == "OTHER":
        _ot = ((bot_settings.get("custom_messages", {}) or {}).get("other") or {}).get("text") or DEFAULT_CUSTOM_MESSAGES["other"]["text"]
        send_message(chat_id, render_body_text(_ot), reply_markup=other_menu())
        if cm_custom_buttons("other"):      # a reply keyboard and inline buttons can't share one message -> extra message only when buttons exist
            send_message(chat_id, "👇", reply_markup={"inline_keyboard": cm_custom_buttons("other")})

    elif _norm_button_label(text) == "TOP USERS":
        txt = build_top_users_lb(chat_id)
        kb = {"inline_keyboard": [
            [{"text": "🔄 Refresh", "icon_custom_emoji_id": "5420155432272438703", "callback_data": "top_users_lb_refresh", "style": "success"}],
            *cm_custom_buttons("top_users")
        ]}
        send_message(chat_id, txt, reply_markup=kb)

    elif _norm_button_label(text) == "BACK":
        _mm = ((bot_settings.get("custom_messages", {}) or {}).get("main_menu") or {}).get("text") or DEFAULT_CUSTOM_MESSAGES["main_menu"]["text"]
        send_message(chat_id, render_body_text(_mm), reply_markup=main_menu(chat_id))
        if cm_custom_buttons("main_menu"):
            send_message(chat_id, "👇", reply_markup={"inline_keyboard": cm_custom_buttons("main_menu")})

def expire_previous_number(chat_id):
    if chat_id in user_active_sessions:
        prev_data = user_active_sessions[chat_id]
        prev_msg_id = prev_data["msg_id"]
        nums = prev_data["nums"]
        
        # Remove from Nexa system so no more messages go to inbox
        for num in nums:
            if num in nexa_assigned_numbers:
                del nexa_assigned_numbers[num]
        save_db()
        
        # Edit previous message and add Expired button
        kb = [[{"text": "Number Expired", "icon_custom_emoji_id": "5336997731481193790", "callback_data": "ignore", "style": "primary"}]]
        try:
            edit_message(chat_id, prev_msg_id, render_body_text("╔═══════════════╗\n║ 💬 Waiting For SMS...\n╚═══════════════╝"), reply_markup={"inline_keyboard": kb})
        except:
            pass
        del user_active_sessions[chat_id]

# ==========================================
# Callback Query Handler
# ==========================================
def handle_callback(call):
    global total_assigned_stats
    chat_id = call["message"]["chat"]["id"]
    chat_type = call["message"]["chat"].get("type", "private")
    data = call.get("data", "")

    # 🌟 Button Loading Fix: Give Response to Telegram immediately when button pressed, so button does not get stuck!
    if not data.startswith("test_p_conn_") and not data.startswith("c_n_") and not data.startswith("g_c_"):
        try: threading.Thread(target=answer_callback, args=(call["id"],)).start()
        except: pass

    if chat_type != "private" and not (data.startswith("wapp_") or data.startswith("wrej_")):
        return
    remember_user_name(call.get("from"))

    msg_id = call["message"]["message_id"]
    try:
        at_live_touch(chat_id, msg_id, data)
    except Exception:
        pass

    if chat_type == "private":
        if is_user_banned(chat_id):
            answer_callback(call["id"], "🚫 You are banned from using this bot!", show_alert=True)
            return

        if not check_force_join(chat_id) and data != "check_fj":
            send_force_join_msg(chat_id)
            return

    if data == "check_fj":
        if check_force_join(chat_id):
            delete_message(chat_id, msg_id)
            send_message(chat_id, render_body_text(f"{PEM['ok']} Thanks for joining! You can now use the bot."), reply_markup=main_menu(chat_id))
            
            # --- PROCESS PENDING REFERRAL ---
            u_data = _get_local_user(chat_id)
            if u_data.get("referred_by") and not u_data.get("ref_paid"):
                inviter = u_data["referred_by"]
                _update_local_user(chat_id, {"ref_paid": True})
                reward = bot_settings.get("refer_reward", 0.2)
                update_balance(inviter, reward)
                _increment_local_user(inviter, "refer_income", reward)
                _increment_local_user(inviter, "total_refers", 1)
                ref_msg = (
                    f"{PEM['gift']} <b>New Referral !</b>\n"
                    f"------------------\n"
                    f"🔥 <b>You Received {reward} {get_currency()}</b>\n"
                    f"------------------\n"
                    f"{PEM['user']} <b>From User ID:</b> <code>{chat_id}</code>"
                )
                send_message(inviter, render_body_text(ref_msg))
        else:
            answer_callback(call["id"], "❌ You haven't joined all channels yet!", show_alert=True)
        return

    if data == "close_msg":
        delete_message(chat_id, msg_id)

    elif data == "top_users_lb_refresh":
        txt = build_top_users_lb(chat_id)
        kb = {"inline_keyboard": [
            [{"text": "🔄 Refresh", "icon_custom_emoji_id": "5420155432272438703", "callback_data": "top_users_lb_refresh", "style": "success"}],
            *cm_custom_buttons("top_users")
        ]}
        edit_message(chat_id, msg_id, txt, reply_markup=kb)
        answer_callback(call["id"], "Refreshed!")

    elif data.startswith("lb_v_"):
        view = data.split("lb_v_")[1]  # today / weekly / alltime
        txt = build_leaderboard_ui(view, requesting_uid=chat_id)
        kb = {"inline_keyboard": [
            [{"text": "🔄 Refresh", "icon_custom_emoji_id": "5420155432272438703", "callback_data": f"lb_v_{view}", "style": "primary"}],
            [{"text": "📅 Today", "icon_custom_emoji_id": "5352694861990501856", "callback_data": "lb_v_today", "style": "primary"},
             {"text": "🚀 Weekly", "icon_custom_emoji_id": "5352694861990501856", "callback_data": "lb_v_weekly", "style": "success"}],
            [{"text": "🏆 All Time", "icon_custom_emoji_id": "5352694861990501856", "callback_data": "lb_v_alltime", "style": "success"}],
            *cm_custom_buttons("leaderboard"),
            [{"text": "❌ Close", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "close_msg", "style": "danger"}]
        ]}
        edit_message(chat_id, msg_id, txt, reply_markup=kb)
        answer_callback(call["id"])

    elif data.startswith("rm_cc_on|||") or data.startswith("rm_cc_off|||"):
        mode, service_c, country_c = data.split("|||", 2)
        cur_kb = call["message"].get("reply_markup", {}).get("inline_keyboard", [])
        flags_all = bot_settings.get("premium_flags", {})

        def _split_num_btn(btn_text):
            """বাটনের লেখা থেকে (prefix, digits) আলাদা করে — prefix হলো flag emoji + স্পেস (যেমন '🇮🇱 ')।"""
            m = re.match(r'^(\D*?)\s*\+?(\d{7,})$', str(btn_text).strip())
            if not m:
                return None, None
            pref = m.group(1)
            return (pref + " " if pref else ""), m.group(2)

        # 🌟 ১) দেশের নাম/ISO থেকে calling code খোঁজা
        calling_code = None
        for code, fdata in flags_all.items():
            if _norm_key(fdata.get("name", "")) == _norm_key(country_c) or fdata.get("iso", "").upper() == country_c.upper():
                calling_code = code
                break

        # 🌟 ২) না পেলে (বা নাম না মিললে) নাম্বারের শুরু দেখে সবচেয়ে লম্বা prefix মিলিয়ে বের করা
        if not calling_code and mode == "rm_cc_on":
            sorted_codes = sorted(flags_all.keys(), key=len, reverse=True)
            for row in cur_kb:
                for btn in row:
                    _, digits = _split_num_btn(btn.get("text", ""))
                    if digits:
                        for code in sorted_codes:
                            if digits.startswith(code):
                                calling_code = code
                                break
                    if calling_code:
                        break
                if calling_code:
                    break

        if not calling_code:
            answer_callback(call["id"], "❌ Country code detect করা যায়নি!", show_alert=True)
            return

        new_kb = []
        for row in cur_kb:
            new_row = []
            for btn in row:
                b = dict(btn)
                cb = b.get("callback_data", "")
                if cb.startswith("rm_cc_on|||") or cb.startswith("rm_cc_off|||"):
                    new_mode = "rm_cc_off" if mode == "rm_cc_on" else "rm_cc_on"
                    b["text"] = "➕ ADD CC" if mode == "rm_cc_on" else "🚫 Remove CC"
                    b["callback_data"] = f"{new_mode}|||{service_c}|||{country_c}"
                else:
                    pref, digits = _split_num_btn(b.get("text", ""))
                    if digits:  # ফোন নাম্বারের মতো দেখতে বাটন (flag emoji থাকলেও কাজ করবে)
                        if mode == "rm_cc_on" and digits.startswith(calling_code):
                            stripped = digits[len(calling_code):]
                            b["text"] = f"{pref}{stripped}"
                            if "copy_text" in b: b["copy_text"] = {"text": stripped}
                        elif mode == "rm_cc_off" and not digits.startswith(calling_code):
                            restored = f"+{calling_code}{digits}"
                            b["text"] = f"{pref}{restored}"
                            if "copy_text" in b: b["copy_text"] = {"text": restored}
                new_row.append(b)
            new_kb.append(new_row)

        edit_message_markup(chat_id, msg_id, {"inline_keyboard": new_kb})
        answer_callback(call["id"], "✅ Country code সরানো হয়েছে!" if mode == "rm_cc_on" else "↩️ Country code ফিরিয়ে দেওয়া হয়েছে!")

    elif data == "set_wallet_addr":
        user_states[chat_id] = "wait_for_wallet_addr"
        temp_data[chat_id] = {"msg_id": msg_id}
        txt = "━━━━━━━━━━━━━━━\n《 📍 <b>SET WALLET ADDRESS</b> 》\n━━━━━━━━━━━━━━━\n📝 <b>আপনার wallet address/নাম্বার পাঠান:</b>\n━━━━━━━━━━━━━━━"
        kb = {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_state", "style": "danger"}]]}
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup=kb)
        answer_callback(call["id"])

    elif data == "profile_withdraw":
        delete_message(chat_id, msg_id)
        handle_message({"chat": {"id": chat_id, "type": "private"}, "text": "💸 WITHDRAWAL", "from": call.get("from", {}), "message_id": msg_id})
        answer_callback(call["id"])

    elif data == "cancel_state":
        if chat_id in user_states: del user_states[chat_id]
        if chat_id in temp_data: del temp_data[chat_id]
        delete_message(chat_id, msg_id)

    elif data == "cancel_2fa":
        if chat_id in user_states: del user_states[chat_id]
        if chat_id in temp_data: del temp_data[chat_id]
        delete_message(chat_id, msg_id)
        answer_callback(call["id"])

    elif data == "gen_2fa":
        user_states[chat_id] = "wait_for_2fa_key"
        temp_data[chat_id] = {"msg_id": msg_id}
        txt = "━━━━━━━━━━━━━━━\n《 🔑 <b>ENTER 2FA KEY</b> 》\n━━━━━━━━━━━━━━━\n📝 <b>SEND YOUR 2FA SECRET KEY</b>\n━━━━━━━━━━━━━━━"
        kb = {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_2fa", "style": "danger"}]]}
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup=kb)
        answer_callback(call["id"])

    elif data.startswith("ref_2fa_"):
        secret = data.replace("ref_2fa_", "")
        try:
            totp = pyotp.TOTP(secret)
            code = totp.now()
            remaining_time = 30 - (int(time.time()) % 30)
            
            success_txt = (
                f"━━━━━━━━━━━━━━━\n"
                f"《 🔐 <b>2FA CODE</b> 》\n"
                f"━━━━━━━━━━━━━━━\n"
                f"🔐 <b>CODE:</b> <code>{code}</code>\n"
                f"━━━━━━━━━━━━━━━\n"
                f"🕓 <b>EXPIRES IN:</b> {remaining_time}s\n"
                f"━━━━━━━━━━━━━━━"
            )
            kb = [[{"text": f"Click to copy {code}", "icon_custom_emoji_id": "5353022963132174959", "copy_text": {"text": code}}],
                  [{"text": "Refresh", "icon_custom_emoji_id": "5420155432272438703", "callback_data": f"ref_2fa_{secret}", "style": "success"},
                   {"text": "New Code", "icon_custom_emoji_id": "5352552689983067014", "callback_data": "gen_2fa", "style": "primary"}],
                  [{"text": "❌ Close", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "close_msg", "style": "danger"}]]
            
            edit_message(chat_id, msg_id, render_body_text(success_txt), reply_markup={"inline_keyboard": kb})
        except:
            answer_callback(call["id"], "❌ Error refreshing code!", show_alert=True)

    elif data == "cancel_abhi_edit":
        if chat_id in user_states: del user_states[chat_id]
        if chat_id in temp_data: del temp_data[chat_id]
        edit_message(chat_id, msg_id, render_body_text("🕹 <b>ARIYAN CONTROL PANEL</b>"), reply_markup=abhi_control_keyboard())
        
    elif data == "dummy_alert":
        answer_callback(call["id"], "This feature will be added later!", show_alert=True)
        
    elif data == "refresh_traffic":
        txt, markup = build_traffic_ui()
        edit_message(chat_id, msg_id, txt, reply_markup=markup)
        answer_callback(call["id"], "✅ Traffic Refreshed!", show_alert=False)

    elif data.startswith("exp_rng_"):
        srv_query = data.replace("exp_rng_", "")
        
        country_stats = {}
        current_time = time.time()
        for t in recent_traffic:
            if current_time - t.get("time", 0) <= TRAFFIC_WINDOW_SECONDS:
                if t.get("service", "").startswith(srv_query):
                    iso = t.get("iso", "XX")
                    flag = t.get("flag", "🌍")
                    if iso not in country_stats:
                        country_stats[iso] = {"count": 0, "flag": flag}
                    country_stats[iso]["count"] += 1
        
        if not country_stats:
            answer_callback(call["id"], "❌ No recent traffic found for this service!", show_alert=True)
            return
            
        kb = []
        for iso, c_data in sorted(country_stats.items(), key=lambda x: x[1]["count"], reverse=True):
            count = c_data["count"]
            c_name = iso
            emoji_id = "5780471598922337683"
            flag_char = "🌍"
            for code, fdata in bot_settings.get("premium_flags", {}).items():
                if fdata.get("iso") == iso:
                    c_name = fdata.get("name", iso)
                    if str(fdata.get("id", "")).isdigit(): emoji_id = fdata["id"]
                    flag_char = fdata.get("char", "🌍")
                    break
            
            btn_text = f"{flag_char} {c_name} ({iso}) - {count} OTP"
            kb.append([{"text": btn_text, "icon_custom_emoji_id": emoji_id, "callback_data": f"exp_c_{srv_query}_{iso}", "style": "primary"}])
            
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "refresh_traffic", "style": "primary"}])
        
        app_full_name, prem_app_html = get_service_info_html(srv_query)
        edit_message(chat_id, msg_id, render_body_text(f"📊 <b>Explore Service: {prem_app_html} {app_full_name}</b>\n\nSelect a country to view available ranges:"), reply_markup={"inline_keyboard": kb})
        answer_callback(call["id"])

    elif data.startswith("exp_c_"):
        parts = data.split("_")
        srv_query = parts[2]
        iso_query = parts[3]
        
        nums = []
        current_time = time.time()
        for t in recent_traffic:
            if current_time - t.get("time", 0) <= TRAFFIC_WINDOW_SECONDS:
                if t.get("service", "").startswith(srv_query) and t.get("iso") == iso_query:
                    num = t.get("number", "").replace("+", "").strip()
                    if num: nums.append(num)
        
        if not nums:
            answer_callback(call["id"], "❌ No recent numbers found for this country!", show_alert=True)
            return
            
        # Only take range from Nexa Services (not Search Countries, as those only have country codes)
        known_ranges = set()
        for s_name, c_dict in bot_settings.get("nexa_services", {}).items():
            for c_name, r_list in c_dict.items():
                for r in r_list:
                    known_ranges.add(r)
                    
        sorted_known = sorted(list(known_ranges), key=len, reverse=True)
        
        r_counts = Counter()
        for num in nums:
            matched = False
            for r in sorted_known:
                if num.startswith(r):
                    r_counts[r] += 1
                    matched = True
                    break
            if not matched:
                if len(num) >= 7:
                    r_counts[num[:7]] += 1
                else:
                    r_counts[num] += 1
                    
        r_list = r_counts.most_common(12)
        
        kb = []
        for r, count in r_list:
            # One button per line
            kb.append([{"text": f"{r} ({count})", "icon_custom_emoji_id": "5352862640592949843", "copy_text": {"text": r}}])
            
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"exp_rng_{srv_query}", "style": "primary"}])
        
        app_full_name, prem_app_html = get_service_info_html(srv_query)
        prem_flag_html = get_flag_info_html(iso_query)
        
        edit_message(chat_id, msg_id, render_body_text(f"📊 <b>Ranges for {prem_app_html} {app_full_name} - {prem_flag_html} {iso_query}</b>\n\nClick on any range to copy it."), reply_markup={"inline_keyboard": kb})
        answer_callback(call["id"])

    # --- User Management Flows Integration ---
    elif data == "user_management":
        edit_message(chat_id, msg_id, get_user_management_text(), reply_markup=user_management_keyboard())

    elif data == "um_manage_balance":
        user_states[chat_id] = "wait_for_um_bal_uid"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the User ID to Manage Balance:"), reply_markup=get_cancel_kb())
        
    elif data == "um_ban_unban":
        user_states[chat_id] = "wait_for_um_ban_uid"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the User ID to Ban or Unban:"), reply_markup=get_cancel_kb())

    elif data == "um_user_profile":
        user_states[chat_id] = "wait_for_um_prof_uid"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the User ID to View Profile:"), reply_markup=get_cancel_kb())

    # --- Menu Design Integration ---
    elif data == "menu_design_list":
        edit_message(chat_id, msg_id, render_body_text(f"🎨 <b>Menu Design Editor</b>\n\nSelect a menu block to edit its Body Text and Inline Buttons. You can use Premium Emojis too!"), reply_markup=menu_design_list_keyboard())

    elif data.startswith("md_tpl_") or data.startswith("md_tpla|"):
        if data.startswith("md_tpla|"):
            _, key, pid = data.split("|", 2)
            pr = (MENU_DESIGN_PRESETS.get(key) or {}).get(pid)
            if pr and key in bot_settings["custom_messages"]:
                bot_settings["custom_messages"][key]["text"] = pr[1]
                save_db()
                answer_callback(call["id"], f"✅ {pr[0]} applied", show_alert=False)
            data = f"md_edit_{key}"
            cb_back = True
        else:
            key = data[len("md_tpl_"):]
            kb_t = [[{"text": f"🎨 {lab}", "callback_data": f"md_tpla|{key}|{pid}", "style": "success"}] for pid, (lab, _t) in (MENU_DESIGN_PRESETS.get(key) or {}).items()]
            kb_t.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"md_edit_{key}", "style": "primary"}])
            edit_message(chat_id, msg_id, render_body_text(f"🎨 <b>Ready-made looks: {key.upper()}</b>\n\nThis replaces the text of this menu (you can still edit it)."), reply_markup={"inline_keyboard": kb_t})
            data = None
        if data:
            cm_text_prev = render_body_text(bot_settings["custom_messages"].get(key, {}).get("text", "..."))
            edit_message(chat_id, msg_id, render_body_text(f"🎨 <b>Editing: {key.upper()}</b>\n\nPreview of current Text:\n{cm_text_prev}"), reply_markup=menu_edit_options_keyboard(key))

    elif data == "md_reset_defaults":
        bot_settings["custom_messages"] = copy.deepcopy(DEFAULT_CUSTOM_MESSAGES)
        for _k in ("group_format", "inbox_format", "upload_broadcast"):      # the rich editors go back to their Default (original) look too
            bot_settings.setdefault(_k, {})["mode"] = "default"
        save_db()
        answer_callback(call["id"], "✅ Resetted to Premium Defaults!", show_alert=True)

    elif data.startswith("md_edit_"):
        answer_callback(call["id"])
        if chat_id in user_states: del user_states[chat_id]
        if chat_id in temp_data: del temp_data[chat_id]
        key = data.replace("md_edit_", "")
        cm_text = render_body_text(bot_settings["custom_messages"].get(key, {}).get("text", "..."))
        try:
            edit_message(chat_id, msg_id, render_body_text(f"🎨 <b>Editing: {key.upper()}</b>\n\nPreview of current Text:\n{cm_text}"), reply_markup=menu_edit_options_keyboard(key))
        except: pass

    elif data.startswith("md_text_"):
        key = data.replace("md_text_", "")
        user_states[chat_id] = "wait_for_menu_text"
        temp_data[chat_id] = {"msg_id": msg_id, "menu_key": key}
        _ph = MENU_DESIGN_HINTS.get(key)
        _ph_txt = ("\n\n<b>Placeholders:</b> <code>" + html.escape(_ph) + "</code>") if _ph else ""
        edit_message(chat_id, msg_id, render_body_text(f"📝 <b>Edit Body: {key.upper()}</b>\n\nSend the new text. You can use Premium Emojis directly here.\n(Use standard HTML like <b>bold</b>, <i>italic</i> for formatting)\nPremium emoji by ID: <code>{{e:ID}}</code> (ID = the premium emoji number){_ph_txt}"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"md_edit_{key}", "style": "danger"}]]})

    elif data.startswith("md_btns_"):
        answer_callback(call["id"]) 
        if chat_id in user_states: del user_states[chat_id] 
        if chat_id in temp_data: del temp_data[chat_id]
        key = data.replace("md_btns_", "")
        try:
            edit_message(chat_id, msg_id, render_body_text(f"⚙️ <b>Edit Inline Buttons: {key.upper()}</b>"), reply_markup=menu_buttons_list_keyboard(key))
        except: pass

    elif data.startswith("md_addbtn_"):
        key = data.replace("md_addbtn_", "")
        user_states[chat_id] = "wait_for_menu_btn"
        temp_data[chat_id] = {"msg_id": msg_id, "menu_key": key}
        quick = [{"text": MENU_BUTTON_LABELS.get(a, "▶️ Start"), "callback_data": f"md_act|{key}|{a}", "style": (MENU_BUTTON_DEFS.get(a) or {}).get("style", "primary")} for a in _BCX_KINDS]
        quick_rows = [quick[i:i + 2] for i in range(0, len(quick), 2)]
        edit_message(chat_id, msg_id, render_body_text(f"➕ <b>Add Button: {key.upper()}</b>\n\n<b>1) Bot action</b> - tap one below (works like the bot's own button):\n\n<b>2) Or send it as text:</b>\n<code>Button Text - https://link.com</code>\n<code>Button Text - [get_number]</code>  (also [traffic] [refer] [profile] [leaderboard] [support] [2fa] [vpn_proxy] [start])\n<code>Button Text - /help</code>  (any bot command)\n\n<i>(Only normal Emojis supported here!)</i>"), reply_markup={"inline_keyboard": quick_rows + [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"md_btns_{key}", "style": "danger"}]]})

    elif data.startswith("md_act|"):
        _, key, act = data.split("|", 2)
        btn = menu_design_action_button(act)
        btns = bot_settings["custom_messages"].setdefault(key, {}).setdefault("buttons", []) if key in bot_settings["custom_messages"] else None
        if btn is None or btns is None:
            answer_callback(call["id"], "❌ Not found", show_alert=True)
        elif any(b.get("callback_data") == btn["callback_data"] for b in btns):
            answer_callback(call["id"], "ℹ️ This button is already added", show_alert=True)
        else:
            btns.append(btn)
            save_db()
            if chat_id in user_states: del user_states[chat_id]
            if chat_id in temp_data: del temp_data[chat_id]
            answer_callback(call["id"], f"✅ {btn['text']} added!", show_alert=False)
            edit_message(chat_id, msg_id, render_body_text(f"{PEM['gear']} <b>Edit Inline Buttons: {key.upper()}</b>"), reply_markup=menu_buttons_list_keyboard(key))

    elif data.startswith("md_delbtn_"):
        parts = data.split("_")
        key = parts[2]
        b_idx = int(parts[3])
        if b_idx < len(bot_settings["custom_messages"][key]["buttons"]):
            del bot_settings["custom_messages"][key]["buttons"][b_idx]
            save_db()
            answer_callback(call["id"], "✅ Button Deleted!", show_alert=True)
            edit_message(chat_id, msg_id, render_body_text(f"⚙️ <b>Edit Inline Buttons: {key.upper()}</b>"), reply_markup=menu_buttons_list_keyboard(key))

    elif data.startswith("sel_wm_"):
        method = data.replace("sel_wm_", "")
        bal = get_user(chat_id).get('balance', 0.0)
        min_w = bot_settings['min_withdraw']
        
        if bal < min_w:
            answer_callback(call["id"], f"❌ Insufficient balance! Minimum {min_w} {get_currency()} required.", show_alert=True)
            return
            
        temp_data[chat_id] = {"method": method, "balance": bal, "msg_id": msg_id}
        user_states[chat_id] = "wait_for_withdraw_amount"
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['ok']} Method: {method}\n💰 Available Balance: {bal} {get_currency()}\n\n📝 Enter the amount you want to withdraw (Min: {min_w} {get_currency()}):"), reply_markup=get_cancel_kb())
        answer_callback(call["id"])

    elif data == "test_message_flow":
        user_states[chat_id] = "wait_for_test_service"
        temp_data[chat_id] = {}
        edit_message(chat_id, msg_id, render_body_text("🧪 <b>Test Mode</b>\n\n📝 Send the Service Name (e.g., IG):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}]]})

    elif data == "manage_emojis":
        _on = premium_emoji_active()
        _ver = bot_settings.get("premium_verified")
        _active = bot_settings.get("emoji_active_set", "normal")
        _status = ("🟢 <b>ON</b> — বটের সব বাটন ও OTP forward এ premium emoji/flag" if _on else "⚪ <b>OFF</b> — সাধারণ emoji/flag ব্যবহার হচ্ছে")
        _active_txt = "🎯 সক্রিয়: <b>Premium</b>" if _active == "premium" else "🎯 সক্রিয়: <b>Normal (Default)</b>"
        if _ver is True:
            _tg = "\n✅ Test Premium: Telegram icon/emoji গ্রহণ করছে — বটের সব বাটনের icon ঠিকভাবে দেখাবে।"
        elif _ver is False:
            _tg = "\n⚠️ Test Premium: Telegram icon/emoji উপেক্ষা করছে (bot owner এর Telegram Premium লাগবে) — নিরাপত্তার জন্য বটের কোনো বাটনেই icon পাঠানো হচ্ছে না।"
        else:
            _tg = "\nℹ️ এখনো Test Premium চালানো হয়নি — যতক্ষণ না verify হবে, নিরাপত্তার জন্য কোনো বাটনেই icon পাঠানো হবে না (flag/emoji টেক্সট ঠিকই থাকবে)।"
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['star']} <b>Premium Emoji Management</b>\n\nMode: {_status}\n{_active_txt}{_tg}\n\nPremium আর Normal (Default) — দুটোই আলাদাভাবে upload/download করা যায়, আর যখন যেটা ইচ্ছা use করা যায়।"), reply_markup=emoji_settings_keyboard())

    elif data == "prem_toggle":
        if not premium_emoji_active() and not _custom_premium_ids_exist():
            answer_callback(call["id"], "❌ আগে Flags/Services .txt upload করুন!", show_alert=True)
        else:
            bot_settings["premium_emoji_on"] = not premium_emoji_active()
            bot_settings["premium_verified"] = None
            save_db()
            if bot_settings["premium_emoji_on"]:
                _ok, _d = _premium_check(chat_id)
            handle_callback({"message": call["message"], "data": "manage_emojis", "id": "internal"})

    elif data == "prem_test":
        _ok, _d = _premium_check(chat_id)
        if _ok is True:
            answer_callback(call["id"], "✅ " + _d, show_alert=True)
        elif _ok is False:
            answer_callback(call["id"], "⚠️ " + _d + " — bot owner (BotFather এ যে অ্যাকাউন্টে বট) এর Telegram Premium লাগবে।", show_alert=True)
        else:
            answer_callback(call["id"], "❌ " + _d, show_alert=True)
        handle_callback({"message": call["message"], "data": "manage_emojis", "id": "internal"})

    elif data == "up_flags_txt":
        user_states[chat_id] = "wait_for_flag_txt"
        edit_message(chat_id, msg_id, render_body_text("📂 Please upload the <b>Flag Emojis</b> <code>.txt</code> file."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_emojis", "style": "danger"}]]})

    elif data == "up_apps_txt":
        user_states[chat_id] = "wait_for_app_txt"
        edit_message(chat_id, msg_id, render_body_text("📂 Please upload the <b>Service Apps</b> <code>.txt</code> file."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_emojis", "style": "danger"}]]})

    elif data == "up_nflags_txt":
        user_states[chat_id] = "wait_for_normal_flag_txt"
        edit_message(chat_id, msg_id, render_body_text("📂 Please upload the <b>Normal (Default) Flags</b> <code>.txt</code> file — same format, IDs are ignored (always plain)."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_emojis", "style": "danger"}]]})

    elif data == "up_napps_txt":
        user_states[chat_id] = "wait_for_normal_app_txt"
        edit_message(chat_id, msg_id, render_body_text("📂 Please upload the <b>Normal (Default) Services</b> <code>.txt</code> file — same format, IDs are ignored (always plain)."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_emojis", "style": "danger"}]]})

    elif data == "dl_nflags_txt":
        content = generate_emoji_txt("flags", source=bot_settings.get("emoji_flags_normal", {}))
        if content:
            send_document(chat_id, "Normal_Flags.txt", content)
            answer_callback(call["id"], "✅ Downloaded!")
        else:
            answer_callback(call["id"], "❌ No Normal Flags found!", show_alert=True)

    elif data == "dl_napps_txt":
        content = generate_emoji_txt("apps", source=bot_settings.get("emoji_apps_normal", {}))
        if content:
            send_document(chat_id, "Normal_Services.txt", content)
            answer_callback(call["id"], "✅ Downloaded!")
        else:
            answer_callback(call["id"], "❌ No Normal Services found!", show_alert=True)

    elif data == "use_premium_set":
        pf, pa = bot_settings.get("emoji_flags_premium", {}), bot_settings.get("emoji_apps_premium", {})
        if not pf and not pa:
            answer_callback(call["id"], "❌ এখনো কোনো Premium Flags/Services upload করা হয়নি!", show_alert=True)
        else:
            if pf: bot_settings["premium_flags"] = copy.deepcopy(pf)
            if pa: bot_settings["premium_apps"] = copy.deepcopy(pa)
            bot_settings["emoji_active_set"] = "premium"
            bot_settings["premium_emoji_on"] = True
            bot_settings["premium_verified"] = None
            save_db()
            answer_callback(call["id"], "✅ এখন Premium সেট সক্রিয়!")
            handle_callback({"message": call["message"], "data": "manage_emojis", "id": "internal"})

    elif data == "use_normal_set":
        bot_settings["premium_flags"] = copy.deepcopy(bot_settings.get("emoji_flags_normal", DEFAULT_PREMIUM_FLAGS))
        bot_settings["premium_apps"] = copy.deepcopy(bot_settings.get("emoji_apps_normal", DEFAULT_PREMIUM_APPS))
        bot_settings["emoji_active_set"] = "normal"
        bot_settings["premium_emoji_on"] = False
        save_db()
        answer_callback(call["id"], "✅ এখন Normal (Default) সেট সক্রিয়!")
        handle_callback({"message": call["message"], "data": "manage_emojis", "id": "internal"})

    elif data == "reset_all_premium_ask":
        txt = ("━━━━━━━━━━━━━━━\n《 🧹 <b>RESET ALL PREMIUM/ICON DATA</b> 》\n━━━━━━━━━━━━━━━\n"
               "এটা মুছে দেবে:\n"
               "• Premium Flags/Services (upload করা সব)\n"
               "• Custom Button Icons (Add by Typing / bulk upload করা সব)\n"
               "• Premium ON/OFF অবস্থা এবং Test Premium এর ফলাফল\n\n"
               "Normal (Default) flag/emoji অক্ষত থাকবে — শুধু premium-সম্পর্কিত সব ডেটা (এই বট চালানো অবস্থায় যা কিছু সেভ হয়েছে, MongoDB/local ফাইল সহ) সাফ হবে।\n\n"
               "⚠️ এটা ফেরানো যায় না।")
        kb = [[{"text": "✅ হ্যাঁ, সব Reset করো", "callback_data": "reset_all_premium_yes", "style": "danger"}],
              [{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_emojis", "style": "primary"}]]
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data == "reset_all_premium_yes":
        bot_settings["premium_flags"] = copy.deepcopy(bot_settings.get("emoji_flags_normal", DEFAULT_PREMIUM_FLAGS))
        bot_settings["premium_apps"] = copy.deepcopy(bot_settings.get("emoji_apps_normal", DEFAULT_PREMIUM_APPS))
        bot_settings["emoji_flags_premium"] = {}
        bot_settings["emoji_apps_premium"] = {}
        bot_settings["emoji_active_set"] = "normal"
        bot_settings["custom_button_icons"] = {}
        bot_settings["premium_emoji_on"] = False
        bot_settings["premium_verified"] = None
        save_db()
        answer_callback(call["id"], "✅ সব Premium/Icon ডেটা মুছে ফেলা হয়েছে — Normal (Default) এ ফিরে এসেছে!", show_alert=True)
        handle_callback({"message": call["message"], "data": "manage_emojis", "id": "internal"})

    elif data == "add_single_emoji":
        user_states[chat_id] = "wait_for_emoji_extract"
        edit_message(chat_id, msg_id, render_body_text("📝 Send any Premium Emoji (e.g.: 🇧🇩 or 🚫):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_emojis", "style": "danger"}]]})

    elif data == "dl_flags_txt":
        content = generate_emoji_txt("flags")
        if content:
            send_document(chat_id, "Flag_Emojis.txt", content)
            answer_callback(call["id"], "✅ Downloaded!")
        else:
            answer_callback(call["id"], "❌ No Flag Emojis found!", show_alert=True)

    elif data == "dl_apps_txt":
        content = generate_emoji_txt("apps")
        if content:
            send_document(chat_id, "Service_Apps.txt", content)
            answer_callback(call["id"], "✅ Downloaded!")
        else:
            answer_callback(call["id"], "❌ No App Emojis found!", show_alert=True)

    elif data == "del_all_flags":
        # 🌟 পুরো তালিকা মুছে না দিয়ে Normal (Default) ব্যাকআপে ফিরিয়ে দেওয়া হয় — admin custom Normal সেট upload করলে সেটাই, নাহলে বটের বিল্ট-ইন ডিফল্ট
        bot_settings["emoji_flags_premium"] = {}
        bot_settings["premium_flags"] = copy.deepcopy(bot_settings.get("emoji_flags_normal", DEFAULT_PREMIUM_FLAGS))
        bot_settings["emoji_active_set"] = "normal"
        if not _custom_premium_ids_exist():
            bot_settings["premium_emoji_on"] = False
            bot_settings["premium_verified"] = None
        save_db()
        answer_callback(call["id"], "✅ Premium Flags সরানো হয়েছে — Normal (Default) flag ফিরে এসেছে!", show_alert=True)
        handle_callback({"message": call["message"], "data": "manage_emojis", "id": "internal"})

    elif data == "del_all_apps":
        bot_settings["emoji_apps_premium"] = {}
        bot_settings["premium_apps"] = copy.deepcopy(bot_settings.get("emoji_apps_normal", DEFAULT_PREMIUM_APPS))
        bot_settings["emoji_active_set"] = "normal"
        if not _custom_premium_ids_exist():
            bot_settings["premium_emoji_on"] = False
            bot_settings["premium_verified"] = None
        save_db()
        answer_callback(call["id"], "✅ Premium Services সরানো হয়েছে — Normal (Default) emoji ফিরে এসেছে!", show_alert=True)
        handle_callback({"message": call["message"], "data": "manage_emojis", "id": "internal"})

    elif data == "broadcast_msg":
        user_states[chat_id] = "wait_for_broadcast"
        edit_message(chat_id, msg_id, render_body_text("📢 <b>Broadcast Mode</b>\n\nSend the message you want to broadcast (Text, Photo, Video, File etc)."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}]]})

    elif data == "upload_num":
        user_states[chat_id] = "wait_for_txt"
        edit_message(chat_id, msg_id, render_body_text("📂 Please upload the numbers in a <b>.txt</b> file."), reply_markup={"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "primary"}]]})

    elif data == "delete_files":
        kb = []
        for b_id, b_data in number_batches.items():
            kb.append([{"text": f"{b_data['filename']} ({len(b_data['numbers'])})", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"del_b_{b_id}", "style": "primary"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "primary"}])
        txt = "🗑 Select a file to delete:" if len(kb) > 1 else f"{PEM['no']} No files found."
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("del_b_"):
        b_id = data.split("del_b_")[1]
        if b_id in number_batches:
            _del_srv = number_batches[b_id].get("service")
            _del_cty = number_batches[b_id].get("country")
            del number_batches[b_id]
            cleanup_rewards(_del_srv, _del_cty)
            save_db()
            answer_callback(call["id"], "✅ File deleted!", show_alert=True)
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "delete_files", "id": call["id"]})

    elif data == "show_used":
        all_nums = set()
        for b in number_batches.values():
            for n in b["numbers"]:
                all_nums.add(n["num"].replace("+", "").strip())
        for n in used_numbers_list:
            all_nums.add(n.replace("+", "").strip())
        otp_used = [n for n in all_nums if n in otp_received_numbers]
        kb = {"inline_keyboard": [[{"text": "Download TXT", "icon_custom_emoji_id": "5257969839313526622", "callback_data": "dl_used", "style": "primary"}], [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "primary"}]]}
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['ok']} <b>Used Numbers:</b> {len(otp_used)}"), reply_markup=kb)

    elif data == "show_unused":
        # 🌟 get_stock_groups() থেকেই ডাটা আসে — Country Selection-এর Stock Count-এর সাথে সবসময় মিলবে
        stock_groups = get_stock_groups()
        groups = {}
        display_names = {}
        for (s_n, c_n), gdata in stock_groups.items():
            nk = f"{s_n}||{c_n}"
            # OTP এসে গেছে এমন নাম্বার বাদ দিয়ে (unused মানে stock-এ আছে + কখনো OTP আসেনি)
            unused_nums = [num for num in gdata["nums"] if num.replace("+", "").strip() not in otp_received_numbers]
            if unused_nums:
                groups[nk] = unused_nums
                display_names[nk] = gdata["display"]

        if not groups:
            answer_callback(call["id"], "No unused stock numbers found!", show_alert=True)
            return

        # চ্যাট-ভিত্তিক ক্যাশে সেভ রাখি যাতে download বাটনে সঠিক লিস্ট পাওয়া যায়
        sorted_groups = sorted(groups.items(), key=lambda x: -len(x[1]))
        temp_data[chat_id] = {"unused_groups": sorted_groups, "unused_display_names": display_names}

        total = sum(len(v) for _, v in sorted_groups)
        kb = []
        for i, (nk, nums) in enumerate(sorted_groups[:30]):
            disp = display_names.get(nk, nk)
            kb.append([{"text": f"{disp} ({len(nums)})", "icon_custom_emoji_id": "5257969839313526622", "callback_data": f"dl_unused_g_{i}", "style": "primary"}])
        kb.append([{"text": "📥 Download All (combined)", "icon_custom_emoji_id": "5257969839313526622", "callback_data": "dl_unused_all", "style": "primary"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['rocket']} <b>Unused Stock Numbers:</b> {total}\n<i>দেশ/সার্ভিস অনুযায়ী নিচে দেখুন:</i>"), reply_markup={"inline_keyboard": kb})

    elif data == "dl_used":
        all_nums = set()
        for b in number_batches.values():
            for n in b["numbers"]:
                all_nums.add(n["num"].replace("+", "").strip())
        for n in used_numbers_list:
            all_nums.add(n.replace("+", "").strip())
        otp_used = [n for n in all_nums if n in otp_received_numbers]
        if not otp_used:
            answer_callback(call["id"], "No OTP received numbers found!", show_alert=True)
            return
        content = "\n".join(otp_used).encode('utf-8')
        send_document(chat_id, "used_otp_numbers.txt", content)
        answer_callback(call["id"])

    elif data.startswith("dl_unused_g_"):
        idx = int(data.split("dl_unused_g_")[1])
        groups = temp_data.get(chat_id, {}).get("unused_groups", [])
        disp_names = temp_data.get(chat_id, {}).get("unused_display_names", {})
        if idx >= len(groups):
            answer_callback(call["id"], "Expired, please reopen the list.", show_alert=True)
            return
        nk, nums = groups[idx]
        disp = disp_names.get(nk, nk)
        safe_name = re.sub(r'[^\w\-]', '_', disp)[:50]
        content = "\n".join(nums).encode('utf-8')
        send_document(chat_id, f"unused_{safe_name}.txt", content)
        answer_callback(call["id"])

    elif data == "dl_unused_all":
        groups = temp_data.get(chat_id, {}).get("unused_groups", [])
        disp_names = temp_data.get(chat_id, {}).get("unused_display_names", {})
        if not groups:
            answer_callback(call["id"], "Expired, please reopen the list.", show_alert=True)
            return
        lines = []
        for nk, nums in groups:
            disp = disp_names.get(nk, nk)
            lines.append(f"=== {disp} ({len(nums)}) ===")
            lines.extend(nums)
            lines.append("")
        content = "\n".join(lines).encode('utf-8')
        send_document(chat_id, "unused_stock_all_countries.txt", content)
        answer_callback(call["id"])

    elif data == "lb_main":
        txt = f"━━━━━━━━━━━━━━━\n《 {PEM['admin']} <b>LEADER BOARD MENU</b> 》\n━━━━━━━━━━━━━━━\n<i>Select a category to view the top performers or history.</i>\n━━━━━━━━━━━━━━━"
        kb = [
            [{"text": "Top Referrers", "icon_custom_emoji_id": "5420145051336485498", "callback_data": "lb_top_refs", "style": "success"}],
            [{"text": "Top OTP Receivers", "icon_custom_emoji_id": "5353001161878182134", "callback_data": "lb_top_otps", "style": "success"}],
            [{"text": "Withdrawal History", "icon_custom_emoji_id": "5348469219761626211", "callback_data": "lb_w_history", "style": "success"}],
            [{"text": "Back to Admin", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "primary"}]
        ]
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("lb_"):
        sub = data.replace("lb_", "")
        edit_message(chat_id, msg_id, render_body_text("⌛ <i>Fetching Data...</i>"))
        
        num_map = {"1": "1️⃣", "2": "2️⃣", "3": "3️⃣", "4": "4️⃣", "5": "5️⃣", "6": "6️⃣", "7": "7️⃣", "8": "8️⃣", "9": "9️⃣", "0": "0️⃣"}
        def get_p_num(n): return "".join([num_map.get(c, c) for c in str(n)])
        
        try:
            if sub == "top_refs":
                title, field, limit_n, icon = "TOP 5 REFERRERS", "total_refers", 5, PEM.get('user', '👥')
                res_txt = ""
                count = 1
                if not res_txt:
                    sorted_users = sorted(local_users_db.items(), key=lambda x: x[1].get(field, 0), reverse=True)[:limit_n]
                    for uid, d in sorted_users:
                        if d.get(field, 0) > 0:
                            p = "└" if count == limit_n else "├"
                            res_txt += f"{p} {get_p_num(count)} <a href='tg://user?id={uid}'>{uid}</a> ➔ <b>{d.get(field,0)}</b>\n"
                            count += 1
                if not res_txt: res_txt = "└ <i>No data found.</i>\n"

            elif sub == "top_otps":
                title, field, limit_n, icon = "TOP 5 OTP RECEIVERS", "total_otps", 5, PEM.get('msg', '📩')
                res_txt = ""
                count = 1
                if not res_txt:
                    sorted_users = sorted(local_users_db.items(), key=lambda x: x[1].get(field, 0), reverse=True)[:limit_n]
                    for uid, d in sorted_users:
                        if d.get(field, 0) > 0:
                            p = "└" if count == limit_n else "├"
                            res_txt += f"{p} {get_p_num(count)} <a href='tg://user?id={uid}'>{uid}</a> ➔ <b>{d.get(field,0)}</b>\n"
                            count += 1
                if not res_txt: res_txt = "└ <i>No data found.</i>\n"

            elif sub == "w_history":
                title, limit_n, icon = "LAST 10 WITHDRAWALS", 10, PEM.get('money', '💸')
                res_txt = ""
                count = 1
                if not res_txt:
                    sorted_ws = sorted(local_withdrawals_db.items(), key=lambda x: x[1].get("timestamp", 0), reverse=True)[:limit_n]
                    for wid, d in sorted_ws:
                        s = str(d.get('status','Pending')).lower()
                        stat_icon = PEM.get('ok','✅') if s in ["approved","success"] else PEM.get('no','❌') if s=="rejected" else "⏳"
                        uid = d.get('user_id','User')
                        p = "└" if count == limit_n else "├"
                        res_txt += f"{p} {get_p_num(count)} <a href='tg://user?id={uid}'>{uid}</a> ➔ <b>{d.get('amount',0)} {get_currency()}</b> {stat_icon}\n"
                        count += 1
                if not res_txt: res_txt = "└ <i>No history found.</i>\n"

            final_msg = f"━━━━━━━━━━━━━━━\n{icon} <b>{title}</b>\n━━━━━━━━━━━━━━━\n{res_txt}━━━━━━━━━━━━━━━"
            kb = [[{"text": "Refresh", "icon_custom_emoji_id": "5420155432272438703", "callback_data": data, "style": "success"}, {"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "lb_main", "style": "primary"}]]
            edit_message(chat_id, msg_id, render_body_text(final_msg), reply_markup={"inline_keyboard": kb})

        except Exception as e:
            edit_message(chat_id, msg_id, render_body_text(f"❌ Error: {e}"), reply_markup={"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "lb_main", "style": "primary"}]]})

    elif data == "back_to_admin":
        if chat_id in user_states: del user_states[chat_id]
        edit_message(chat_id, msg_id, get_admin_text(), reply_markup=admin_panel_keyboard())
        
    elif data == "system_settings":
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['gear']} <b>System Settings</b>\nManage advanced bot configurations below:"), reply_markup=system_settings_keyboard())

    elif data == "set_currency":
        user_states[chat_id] = "wait_for_currency"
        txt = f"━━━━━━━━━━━━━━━\n《 💱 <b>SET CURRENCY</b> 》\n━━━━━━━━━━━━━━━\n📝 <b>Current:</b> <code>{get_currency()}</code>\n\nSend the new currency label (e.g. <code>USDT</code>, <code>BDT</code>, <code>TK</code>, <code>INR</code>):"
        kb = {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}]]}
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup=kb)

    # ==========================================
    # 🎯 Country Rewards Management (Service + Country ভিত্তিক আলাদা OTP reward)
    # ==========================================
    elif data == "cr_manage":
        local_srvs = set([b["service"] for b in number_batches.values() if b["numbers"]])
        nexa_srvs = set(bot_settings.get("nexa_services", {}).keys())
        voltx_srvs = set(bot_settings.get("voltx_services", {}).keys())
        yehub_srvs = set(bot_settings.get("yehub_services", {}).keys())
        all_services = sorted(local_srvs.union(nexa_srvs).union(voltx_srvs).union(yehub_srvs).union(multi_service_names(False)))
        # 🧹 Saved reward আছে কিন্তু এই নামে এখন কোনো service নেই (orphan) — সেগুলোও দেখাই যাতে Reset করা যায়
        _known_norm = set(_norm_key(x) for x in all_services)
        orphan_srvs = sorted(set(k.split("|", 1)[0] for k in bot_settings.get("service_country_rewards", {}) if "|" in k) - _known_norm)

        txt = f"━━━━━━━━━━━━━━━\n《 🎯 <b>COUNTRY REWARDS</b> 》\n━━━━━━━━━━━━━━━\n📝 Select a service to set custom OTP rewards per country.\n💡 Default reward (used when nothing is set): <b>{bot_settings.get('otp_reward', 0.0)} {get_currency()}</b>"
        kb = []
        if not all_services:
            kb.append([{"text": "❌ No services found", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "dummy_alert", "style": "danger"}])
        for s in all_services:
            kb.append([{"text": f"{s}", "icon_custom_emoji_id": "5352694861990501856", "callback_data": f"cr_svc|||{s}", "style": "primary"}])
        for s in orphan_srvs:
            kb.append([{"text": f"⚠️ {s} (saved only)", "icon_custom_emoji_id": "5352694861990501856", "callback_data": f"cr_svc|||{s}", "style": "danger"}])
        _stale_n = len(stale_reward_keys())
        if _stale_n:
            kb.append([{"text": f"🧹 Delete stale rewards ({_stale_n})", "icon_custom_emoji_id": "5192812028632274956", "callback_data": "cr_purge_ask", "style": "danger"}])
        kb.append([{"text": "🔧 Auto-Fix Typos", "icon_custom_emoji_id": "5192812028632274956", "callback_data": "cr_autofix", "style": "success"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data == "cr_autofix":
        fixed = _fuzzy_fix_country_rewards()
        save_db()
        if fixed:
            lines = "\n".join(f"• <code>{html.escape(old)}</code> → <code>{html.escape(new)}</code>" for old, new, _ in fixed[:20])
            more = f"\n...and {len(fixed) - 20} more" if len(fixed) > 20 else ""
            txt = f"🔧 <b>Fixed {len(fixed)} entr{'y' if len(fixed)==1 else 'ies'}!</b>\n\n{lines}{more}"
        else:
            txt = "✅ No typos found — all saved country names already match real country names!"
        kb = [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cr_manage", "style": "primary"}]]
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    # ==========================================
    # 🧹 Storage Cleanup — user balance/OTP/refer stats কখনো না ছুঁয়ে অপ্রয়োজনীয় ডেটা পরিষ্কার
    # ==========================================
    elif data == "storage_cleanup_view":
        s = storage_cleanup_stats()
        txt = (f"━━━━━━━━━━━━━━━\n《 🧹 <b>STORAGE CLEANUP</b> 》\n➖➖➖➖➖➖➖➖\n"
               f"📦 Number Batches: <b>{s['total_batches']}</b> (<b>{s['empty_batches']}</b> empty — safe to remove)\n"
               f"📱 Used Numbers List: <b>{s['total_used_numbers']}</b> (<b>{s['orphaned_used_numbers']}</b> orphaned — safe to remove)\n"
               f"📊 Traffic Log: <b>{s['total_traffic']}</b> (<b>{s['traffic_excess']}</b> beyond the last {RECENT_TRAFFIC_CAP} — safe to trim)\n"
               f"👥 Total Users: <b>{s['total_users']}</b>\n\n"
               f"✅ <b>Guaranteed untouched:</b> user balance, total OTPs, refer balance/count, and withdrawal history — Storage Cleanup never modifies these.\n\n"
               f"Run cleanup now?")
        kb = [
            [{"text": "🧹 Run Cleanup Now", "icon_custom_emoji_id": "5422557736330106570", "callback_data": "storage_cleanup_run", "style": "danger"}],
            [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
        ]
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data == "storage_cleanup_run":
        before = run_storage_cleanup()
        after = storage_cleanup_stats()
        txt = (f"✅ <b>Cleanup Complete!</b>\n\n"
               f"📦 Batches: {before['total_batches']} → <b>{after['total_batches']}</b> (removed {before['empty_batches']} empty)\n"
               f"📱 Used Numbers: {before['total_used_numbers']} → <b>{after['total_used_numbers']}</b> (removed {before['orphaned_used_numbers']} orphaned)\n"
               f"📊 Traffic Log: {before['total_traffic']} → <b>{after['total_traffic']}</b>\n\n"
               f"👥 Users: <b>{after['total_users']}</b> — balances, OTP counts, refer stats all untouched.")
        kb = [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]]
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data == "cr_purge_ask":
        stale = stale_reward_keys()
        if not stale:
            answer_callback(call["id"], "✅ কোনো stale reward নেই!", show_alert=True)
            handle_callback({"message": call["message"], "data": "cr_manage", "id": "internal"})
        else:
            shown = "\n".join(f"• {html.escape(k.replace('|', ' — '))} = {bot_settings['service_country_rewards'][k]}" for k in stale[:30])
            more = f"\n... +{len(stale) - 30} more" if len(stale) > 30 else ""
            txt = (f"━━━━━━━━━━━━━━━\n《 🧹 <b>DELETE STALE REWARDS</b> 》\n━━━━━━━━━━━━━━━\n"
                   f"এই <b>{len(stale)}</b>টা reward এর Service+Country এখন আর কোনো লিস্ট/Nexa/VoltX এ নেই:\n\n{shown}{more}\n\n"
                   f"⚠️ মুছে ফেললে আবার লাগলে নতুন করে সেট করতে হবে।")
            kb = [[{"text": "✅ Yes, Delete All", "icon_custom_emoji_id": "5192812028632274956", "callback_data": "cr_purge_yes", "style": "danger"}],
                  [{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cr_manage", "style": "primary"}]]
            edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data == "cr_purge_yes":
        stale = stale_reward_keys()
        for k in stale:
            bot_settings.get("service_country_rewards", {}).pop(k, None)
        if stale:
            save_db()
        answer_callback(call["id"], f"🧹 {len(stale)}টা stale reward মুছে ফেলা হয়েছে!", show_alert=True)
        handle_callback({"message": call["message"], "data": "cr_manage", "id": "internal"})

    elif data.startswith("cr_svc|||"):
        service = data.split("|||", 1)[1]
        stock_groups = get_stock_groups(only_service=service)
        country_display = {}
        for (s_n, c_n), gdata in stock_groups.items():
            country_display[c_n] = gdata["display_country"]
        nexa_cnts = set(bot_settings.get("nexa_services", {}).get(service, {}).keys())
        voltx_cnts = set(bot_settings.get("voltx_services", {}).get(service, {}).keys())
        yehub_cnts = set(bot_settings.get("yehub_services", {}).get(service, {}).keys())
        for c in nexa_cnts.union(voltx_cnts).union(yehub_cnts).union(multi_country_names(service, False)):
            nk = _norm_key(c)
            if nk not in country_display:
                country_display[nk] = c.strip()
        for _k in bot_settings.get("service_country_rewards", {}):
            if "|" in _k:
                _ks, _kc = _k.split("|", 1)
                if _ks == _norm_key(service) and _kc not in country_display:
                    country_display[_kc] = _kc.title()
        all_countries = sorted(country_display.values())

        txt = f"━━━━━━━━━━━━━━━\n《 🎯 <b>{html.escape(service)} — Country Rewards</b> 》\n━━━━━━━━━━━━━━━\n📝 Select a country to view/set its custom reward.\n💡 Default: <b>{bot_settings.get('otp_reward', 0.0)} {get_currency()}</b>"
        kb = []
        if not all_countries:
            kb.append([{"text": "❌ No countries found", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "dummy_alert", "style": "danger"}])
        for c in all_countries:
            reward_val = get_otp_reward(service, country_name=c)
            kb.append([{"text": f"{_format_country_display(c)} — {reward_val} {get_currency()}", "icon_custom_emoji_id": "5780471598922337683", "callback_data": f"cr_cty|||{service}|||{c}", "style": "primary"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cr_manage", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("cr_cty|||"):
        _, service, country = data.split("|||", 2)
        rewards = bot_settings.get("service_country_rewards", {})
        key = f"{_norm_key(service)}|{_norm_key(country)}"
        has_custom = key in rewards
        current_val = get_otp_reward(service, country_name=country)

        user_states[chat_id] = "wait_for_country_reward"
        temp_data[chat_id] = {"service": service, "country": country, "msg_id": msg_id}

        txt = (f"━━━━━━━━━━━━━━━\n《 🎯 <b>SET REWARD</b> 》\n━━━━━━━━━━━━━━━\n"
               f"📦 <b>Service:</b> {html.escape(service)}\n🌍 <b>Country:</b> {html.escape(country)}\n"
               f"💰 <b>Current:</b> {current_val} {get_currency()} {'(custom)' if has_custom else '(default)'}\n\n"
               f"📝 Send the new reward value for this service+country (e.g. <code>0.15</code>):")
        kb_rows = []
        if has_custom:
            kb_rows.append([{"text": "♻️ Reset to Default", "icon_custom_emoji_id": "5192812028632274956", "callback_data": f"cr_reset|||{service}|||{country}", "style": "danger"}])
        kb_rows.append([{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"cr_svc|||{service}", "style": "danger"}])
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb_rows})

    elif data.startswith("cr_reset|||"):
        _, service, country = data.split("|||", 2)
        key = f"{_norm_key(service)}|{_norm_key(country)}"
        if key in bot_settings.get("service_country_rewards", {}):
            del bot_settings["service_country_rewards"][key]
            save_db()
        if chat_id in user_states: del user_states[chat_id]
        if chat_id in temp_data: del temp_data[chat_id]
        answer_callback(call["id"], "♻️ Reset to default reward!")
        handle_callback({"message": call["message"], "data": f"cr_svc|||{service}", "id": "internal"})

    # ==========================================
    # 🎨 Color Settings (পুরো bot এর button color admin panel থেকে নিয়ন্ত্রণ)
    # ==========================================
    elif data == "color_settings":
        mode = bot_settings.get("ui_color_mode", "on")
        mode_label = {"on": "✅ ON (Original Mixed Colors)", "off": "🚫 OFF (No Colors)", "primary": "🔵 All Blue", "success": "🟢 All Green", "danger": "🔴 All Red", "custom": "🎨 Custom (Manual)"}.get(mode, mode)
        txt = (f"━━━━━━━━━━━━━━━\n《 🎨 <b>COLOR SETTINGS</b> 》\n━━━━━━━━━━━━━━━\n"
               f"📝 Current Mode: <b>{mode_label}</b>\n\n"
               f"Select how button colors should look across the whole bot:")
        def mark(m, label):
            return f"✅ {label}" if mode == m else label
        kb = [
            [{"text": mark("on", "Colors ON (Original)"), "icon_custom_emoji_id": "5309941498500530092", "callback_data": "set_color_mode|||on", "style": "success"}],
            [{"text": mark("off", "Colors OFF"), "icon_custom_emoji_id": "5237230852178391920", "callback_data": "set_color_mode|||off", "style": "danger"}],
            [{"text": mark("primary", "All Blue"), "icon_custom_emoji_id": "5237250447367676624", "callback_data": "set_color_mode|||primary", "style": "primary"}],
            [{"text": mark("success", "All Green"), "icon_custom_emoji_id": "5237223690198978117", "callback_data": "set_color_mode|||success", "style": "success"}],
            [{"text": mark("danger", "All Red"), "icon_custom_emoji_id": "5237230852178391920", "callback_data": "set_color_mode|||danger", "style": "danger"}],
            [{"text": mark("custom", "🎨 Custom (Manual) — set each button yourself"), "icon_custom_emoji_id": "5352862640592949843", "callback_data": "custom_colors_manage", "style": "primary"}],
            [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
        ]
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("set_color_mode|||"):
        new_mode = data.split("|||", 1)[1]
        bot_settings["ui_color_mode"] = new_mode
        save_db()
        answer_callback(call["id"], "🎨 Color mode updated!")
        handle_callback({"message": call["message"], "data": "color_settings", "id": "internal"})

    elif data == "custom_colors_manage":
        custom_colors = bot_settings.get("custom_button_colors", {})
        style_emoji = {"primary": "🔵", "success": "🟢", "danger": "🔴", "default": "⚪", "original": "🎨"}
        style_name = {"primary": "BLUE", "success": "GREEN", "danger": "RED", "default": "TELEGRAM DEFAULT", "original": "ORIGINAL (not set)"}
        txt = (f"━━━━━━━━━━━━━━━\n《 🎨 <b>CUSTOM BUTTON COLORS</b> 》\n━━━━━━━━━━━━━━━\n"
               f"📝 প্রতিটা বাটনে ক্লিক করলে তার রং Blue → Green → Red → Telegram Default ক্রমে বদলাবে।\n"
               f"⚠️ কিছু বাটনের রং বদলালে mode স্বয়ংক্রিয়ভাবে <b>Custom</b> এ চলে যাবে।")
        kb = []
        for key, label in CUSTOM_COLOR_CATEGORIES:
            cur_style = custom_colors.get(key, "original")
            _btn = {"text": f"{label} — {style_emoji.get(cur_style, '⚪')} {style_name.get(cur_style, cur_style.upper())}", "icon_custom_emoji_id": "5352862640592949843", "callback_data": f"cc_cycle|||{key}"}
            if cur_style not in ("default", "original"): _btn["style"] = cur_style
            kb.append([_btn])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "color_settings", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("cc_cycle|||"):
        key = data.split("|||", 1)[1]
        order = ["primary", "success", "danger", "default"]
        cur = bot_settings.get("custom_button_colors", {}).get(key)
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "primary"
        bot_settings.setdefault("custom_button_colors", {})[key] = nxt
        bot_settings["ui_color_mode"] = "custom"
        save_db()
        answer_callback(call["id"], f"🎨 Updated!")
        handle_callback({"message": call["message"], "data": "custom_colors_manage", "id": "internal"})

    # ==========================================
    # 🖼 Button Icons — বটের যেকোনো বাটনের icon আলাদাভাবে সেট করা (text মিলিয়ে সব জায়গায় প্রয়োগ হয়)
    # ==========================================
    elif data == "btn_icons_manage":
        overrides = bot_settings.get("custom_button_icons", {})
        txt = (f"━━━━━━━━━━━━━━━\n《 🖼 <b>BUTTON ICONS</b> 》\n➖➖➖➖➖➖➖➖\n"
               f"📝 বটের যেকোনো বাটনের (GET NUMBER, TRAFFIC, Refer, Admin Panel, Back — লিটারেলি যেকোনো বাটন) icon আলাদাভাবে সেট করতে পারবেন। যেই বাটনের text মিলবে, সেই বাটন <b>যেখানেই ব্যবহার হয়</b> (main menu, admin panel, যেকোনো সাবমেনু) সব জায়গায় নতুন icon বসে যাবে।\n\n"
               f"📝 Premium এবং Free (সাধারণ) দুই ধরনের emoji-ই ব্যবহার করা যাবে। (Free emoji বাটনের icon slot এ বসে না — বদলে বাটনের টেক্সটের শুরুতে emoji-টা বসে যায়, যেহেতু Telegram এর icon slot শুধু Premium emoji-ই নেয়।)")
        kb = []
        if not overrides:
            kb.append([{"text": "কোনো Custom Button Icon নেই", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "dummy_alert", "style": "danger"}])
        else:
            for label in sorted(overrides.keys()):
                ov = overrides[label]
                if isinstance(ov, dict) and ov.get("type") == "free":
                    row_text = f"{ov.get('char', '🖼')} {label}"
                    row_icon = "5257969839313526622"
                elif isinstance(ov, dict) and str(ov.get("id", "")).isdigit():
                    row_text = f"🖼 {label}"
                    row_icon = ov["id"]
                elif str(ov).isdigit():
                    row_text = f"🖼 {label}"
                    row_icon = ov
                else:
                    row_text = f"🖼 {label}"
                    row_icon = "5257969839313526622"
                kb.append([
                    {"text": row_text, "icon_custom_emoji_id": row_icon, "callback_data": "dummy_alert", "style": "primary"},
                    {"text": "🗑 Delete", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"btn_icon_del|||{label}", "style": "danger"}
                ])
        kb.append([{"text": "📋 Quick Pick (browse buttons)", "icon_custom_emoji_id": "5352862640592949843", "callback_data": "btn_icon_quickpick", "style": "success"}])
        kb.append([{"text": "➕ Add by Typing", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "btn_icon_add", "style": "success"}])
        kb.append([{"text": "Upload Button Icons (TXT)", "callback_data": "up_btnicon_txt", "style": "primary"},
                   {"text": "Download Button Icons", "callback_data": "dl_btnicon_txt", "style": "primary"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data == "up_btnicon_txt":
        user_states[chat_id] = "wait_for_btnicon_txt"
        edit_message(chat_id, msg_id, render_body_text("📂 Please upload the <b>Button Icons</b> <code>.txt</code> file (same format as Services — <code>Label {\"emoji\": \"...\", \"id\": \"...\"}</code>). Blank <code>id</code> uses the emoji as free/plain text instead."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "btn_icons_manage", "style": "danger"}]]})

    elif data == "dl_btnicon_txt":
        overrides = bot_settings.get("custom_button_icons", {})
        lines = []
        for label, ov in overrides.items():
            if isinstance(ov, dict) and ov.get("type") == "free":
                ch, eid = ov.get("char", "🔘"), ""
            elif isinstance(ov, dict):
                ch, eid = ov.get("char", "🔘"), ov.get("id", "")
            else:
                ch, eid = "🔘", str(ov)
            lines.append(f'{ch} {label} ' + json.dumps({"emoji": ch, "id": eid}, ensure_ascii=False))
        content = "\n".join(lines)
        if content:
            send_document(chat_id, "Button_Icons.txt", content)
            answer_callback(call["id"], "✅ Downloaded!")
        else:
            answer_callback(call["id"], "❌ কোনো Custom Button Icon সেট করা নেই!", show_alert=True)

    elif data == "btn_icon_quickpick":
        overrides = bot_settings.get("custom_button_icons", {})
        txt = "《 📋 QUICK PICK 》\n\n📝 বটের পরিচিত বাটনগুলোর একটা তালিকা — ট্যাপ করলেই সরাসরি সেই বাটনের নতুন icon পাঠাতে বলবে। তালিকায় না থাকলে 'Add by Typing' ব্যবহার করুন।"
        kb = []
        row = []
        for label in QUICK_PICK_BUTTON_LABELS:
            norm = _norm_button_label(label)
            ov = overrides.get(norm)
            dot = "🟢" if ov else "⚪"
            if isinstance(ov, dict) and str(ov.get("id", "")).isdigit():
                preview_icon = ov["id"]
            else:
                preview_icon = "5257969839313526622"
            row.append({"text": f"{dot} {label}", "icon_custom_emoji_id": preview_icon, "callback_data": f"btn_icon_qp|||{label}", "style": "primary"})
            if len(row) == 2:
                kb.append(row)
                row = []
        if row:
            kb.append(row)
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "btn_icons_manage", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("btn_icon_qp|||"):
        label = _norm_button_label(data.split("|||", 1)[1])
        temp_data[chat_id] = {"btn_label": label}
        user_states[chat_id] = "wait_for_button_icon_emoji"
        overrides = bot_settings.get("custom_button_icons", {})
        kb_rows = []
        if label in overrides:
            kb_rows.append([{"text": "♻️ Reset to Default", "icon_custom_emoji_id": "5192812028632274956", "callback_data": f"btn_icon_del|||{label}", "style": "danger"}])
        kb_rows.append([{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "btn_icon_quickpick", "style": "danger"}])
        txt = f"📝 Target: <b>{html.escape(label)}</b>\n\nSend any emoji (free or Premium) to use as this button's icon:"
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb_rows})

    elif data == "btn_icon_add":
        user_states[chat_id] = "wait_for_button_icon_text"
        txt = ("《 🖼 ADD BUTTON ICON 》\n\n📝 যেই বাটনের icon বদলাতে চান তার লেখা টাইপ করুন (emoji বাদ দিয়ে শুধু লেখাটুকু হলেই চলবে) — যেমন:\n"
               "<code>GET NUMBER</code>, <code>TRAFFIC</code>, <code>Refer</code>, <code>Admin Panel</code>, <code>Back</code>")
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "btn_icons_manage", "style": "danger"}]]})

    elif data.startswith("btn_icon_del|||"):
        label = data.split("|||", 1)[1]
        overrides = bot_settings.get("custom_button_icons", {})
        if label in overrides:
            del overrides[label]
            save_db()
        if chat_id in user_states: del user_states[chat_id]
        if chat_id in temp_data: del temp_data[chat_id]
        answer_callback(call["id"], "🗑 Deleted!")
        handle_callback({"message": call["message"], "data": "btn_icons_manage", "id": "internal"})

    # ==========================================
    # 📋 Menu Button Visibility (main menu এর প্রতিটা বাটন ON/OFF করা যায়)
    # ==========================================
    elif data == "menu_buttons_manage":
        enabled = bot_settings.get("menu_buttons", {})
        txt = (f"━━━━━━━━━━━━━━━\n《 📋 <b>MENU BUTTONS</b> 》\n➖➖➖➖➖➖➖➖\n"
               f"📝 যেকোনো বাটন ট্যাপ করে ON/OFF করুন — OFF করলে সেটা ইউজারের main menu তে আর দেখাবে না, ON করলে আবার দেখাবে।")
        kb = []
        for key, label in MENU_BUTTON_LABELS.items():
            is_on = enabled.get(key, DEFAULT_MENU_BUTTONS_STATE.get(key, True))
            status = "✅ ON" if is_on else "⚪ OFF"
            _mb = {"text": f"{label} — {status}", "callback_data": f"mb_toggle|||{key}", "style": "success" if is_on else "danger"}
            if MENU_BUTTON_DEFS[key].get("icon_custom_emoji_id"): _mb["icon_custom_emoji_id"] = MENU_BUTTON_DEFS[key]["icon_custom_emoji_id"]
            kb.append([_mb])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("mb_toggle|||"):
        key = data.split("|||", 1)[1]
        enabled = bot_settings.setdefault("menu_buttons", {})
        cur = enabled.get(key, DEFAULT_MENU_BUTTONS_STATE.get(key, True))
        enabled[key] = not cur
        save_db()
        answer_callback(call["id"], f"{'✅ ON' if enabled[key] else '⚪ OFF'}!")
        handle_callback({"message": call["message"], "data": "menu_buttons_manage", "id": "internal"})


    # ==========================================
    # 🌟 VoltX Services Management Callbacks
    # ==========================================
    elif data == "manage_vx_srv":
        if "voltx_services" not in bot_settings: bot_settings["voltx_services"] = {}
        vx_srvs = bot_settings["voltx_services"]
        kb = []
        for srv_name in vx_srvs:
            cnt_count = len(vx_srvs[srv_name])
            kb.append([{"text": f"📦 {srv_name} ({cnt_count} countries)", "icon_custom_emoji_id": "5192739271886282680", "callback_data": f"vx_srv|||{srv_name}", "style": "primary"}])
        kb.append([{"text": "➕ Add Service", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "vx_add_srv", "style": "success"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_panels", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"📦 <b>VoltX Services Manager</b>\nManage your VoltX API-based services below:"), reply_markup={"inline_keyboard": kb})

    elif data == "vx_add_srv":
        user_states[chat_id] = "wait_vx_srv_name"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the <b>Service Name</b>:\n<i>Example: WhatsApp</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_vx_srv", "style": "danger"}]]})

    elif data.startswith("vx_srv|||"):
        srv = data.split("|||", 1)[1]
        if srv not in bot_settings.get("voltx_services", {}):
            answer_callback(call["id"], "❌ Service not found!", show_alert=True)
            return
        vx_cnt = bot_settings["voltx_services"].get(srv, {})
        kb = []
        flags_db = bot_settings.get("premium_flags", {})
        for cnt_name, ranges in vx_cnt.items():
            flag_char = "🌍"
            for flag_code, flag_data in flags_db.items():
                iso = flag_data.get("iso", "").upper()
                name = flag_data.get("name", "").upper()
                if cnt_name.upper() == iso or cnt_name.upper() == name or cnt_name.upper() in name or name in cnt_name.upper():
                    flag_char = flag_data.get("char", "🌍")
                    break
            kb.append([{"text": f"{flag_char} {cnt_name} ({len(ranges)} ranges)", "icon_custom_emoji_id": "5780471598922337683", "callback_data": f"vx_cnt|||{srv}|||{cnt_name}", "style": "primary"}])
        kb.append([{"text": "➕ Add Range", "icon_custom_emoji_id": "5352552689983067014", "callback_data": f"vx_add_range_auto|||{srv}", "style": "success"},
                   {"text": "➖ Remove Range", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"vx_rm_list|||{srv}", "style": "danger"}])
        kb.append([{"text": "➕ Add Country Manually", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"vx_add_cnt|||{srv}", "style": "primary"}])
        kb.append([{"text": "🗑 Delete Service", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"vx_del_srv|||{srv}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_vx_srv", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"🌍 <b>{srv} Countries</b>\nManage countries for this VoltX service:"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("vx_add_range_auto|||"):
        srv = data.split("|||", 1)[1]
        user_states[chat_id] = "wait_vx_range_auto"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send a <b>full example number</b> or prefix for <b>{srv}</b> (e.g. <code>8801712345678</code>, <code>+8801712</code>) — country will be auto-detected from it:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"vx_srv|||{srv}", "style": "danger"}]]})

    elif data.startswith("vx_add_cnt|||"):
        srv = data.split("|||", 1)[1]
        user_states[chat_id] = "wait_vx_cnt_name"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the <b>Country Name</b> for <b>{srv}</b>:\n<i>Example: India</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"vx_srv|||{srv}", "style": "danger"}]]})

    elif data.startswith("vx_cnt|||"):
        _, srv, cnt = data.split("|||", 2)
        ranges = bot_settings.get("voltx_services", {}).get(srv, {}).get(cnt, [])
        ranges_text = "\n".join([f"• <code>{r}</code>" for r in ranges]) if ranges else "<i>No ranges yet</i>"
        kb = []
        for r in ranges:
            kb.append([{"text": f"❌ {r}", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"vx_dr|||{srv}|||{cnt}|||{r}", "style": "danger"}])
        kb.append([{"text": "➕ Add Range/Prefix", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"vx_add_rng|||{srv}|||{cnt}", "style": "success"}])
        kb.append([{"text": "🗑 Delete Country", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"vx_del_cnt|||{srv}|||{cnt}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"vx_srv|||{srv}", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"📱 <b>{srv} → {cnt}</b>\n\n{ranges_text}"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("vx_add_rng|||"):
        _, srv, cnt = data.split("|||", 2)
        user_states[chat_id] = "wait_vx_addr"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv, "cnt": cnt}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the <b>Number Prefix/Range</b> for <b>{cnt}</b>:\n<i>Example: 88017, 91981XXX</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"vx_cnt|||{srv}|||{cnt}", "style": "danger"}]]})

    elif data.startswith("vx_dr|||"):
        _, srv, cnt, rng = data.split("|||", 3)
        if srv in bot_settings.get("voltx_services", {}) and cnt in bot_settings["voltx_services"][srv]:
            if rng in bot_settings["voltx_services"][srv][cnt]:
                bot_settings["voltx_services"][srv][cnt].remove(rng)
                save_db()
        answer_callback(call["id"], f"✅ Range {rng} deleted!", show_alert=True)
        handle_callback({"message": call["message"], "data": f"vx_cnt|||{srv}|||{cnt}", "id": "internal"})

    elif data.startswith("vx_del_srv|||"):
        srv = data.split("|||", 1)[1]
        if srv in bot_settings.get("voltx_services", {}):
            del bot_settings["voltx_services"][srv]
            cleanup_rewards(srv)
            save_db()
        answer_callback(call["id"], f"✅ Service {srv} deleted!", show_alert=True)
        handle_callback({"message": call["message"], "data": "manage_vx_srv", "id": "internal"})

    elif data.startswith("vx_del_cnt|||"):
        _, srv, cnt = data.split("|||", 2)
        if srv in bot_settings.get("voltx_services", {}) and cnt in bot_settings["voltx_services"][srv]:
            del bot_settings["voltx_services"][srv][cnt]
            cleanup_rewards(srv, cnt)
            save_db()
        answer_callback(call["id"], f"✅ Country {cnt} deleted!", show_alert=True)
        handle_callback({"message": call["message"], "data": f"vx_srv|||{srv}", "id": "internal"})

    elif data.startswith("manage_vx_srv_"):
        # Panel-specific VoltX services (from panel_config_keyboard button)
        idx = int(data.split("_")[3])
        handle_callback({"message": call["message"], "data": "manage_vx_srv", "id": call["id"]})

    # ==========================================
    # 🌟 YEHUB/YESMS Services Management Callbacks
    # (VoltX থেকে সম্পূর্ণ আলাদা — নিজের bot_settings["yehub_services"] — কিন্তু একই এক range_id ধারণা,
    # শুধু VoltX-এর মতো একাধিক range/list না, YEHUB-এ প্রতি Service+Country-তে একটাই range_id থাকে)
    # ==========================================
    elif data == "manage_yehub_srv":
        bot_settings.setdefault("yehub_services", {})
        y_srvs = bot_settings["yehub_services"]
        kb = []
        for srv_name in y_srvs:
            cnt_count = len(y_srvs[srv_name])
            kb.append([{"text": f"📦 {srv_name} ({cnt_count} countries)", "icon_custom_emoji_id": "5192739271886282680", "callback_data": f"yehub_srv|||{srv_name}", "style": "primary"}])
        kb.append([{"text": "➕ Add Service", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "yehub_add_srv", "style": "success"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_panels", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text("📦 <b>YEHUB/YESMS Services Manager</b>\nManage your YEHUB services below — প্রতি দেশের জন্য একটা করে Range ID লাগবে:"), reply_markup={"inline_keyboard": kb})

    elif data == "yehub_add_srv":
        user_states[chat_id] = "wait_yehub_srv_name"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the <b>Service Name</b>:\n<i>Example: WhatsApp</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_yehub_srv", "style": "danger"}]]})

    elif data.startswith("yehub_srv|||"):
        srv = data.split("|||", 1)[1]
        if srv not in bot_settings.get("yehub_services", {}):
            answer_callback(call["id"], "❌ Service not found!", show_alert=True)
            return
        y_cnt = bot_settings["yehub_services"].get(srv, {})
        kb = []
        flags_db = bot_settings.get("premium_flags", {})
        for cnt_name, cfg in y_cnt.items():
            flag_char = "🌍"
            for flag_code, flag_data in flags_db.items():
                iso = flag_data.get("iso", "").upper()
                name = flag_data.get("name", "").upper()
                if cnt_name.upper() == iso or cnt_name.upper() == name or cnt_name.upper() in name or name in cnt_name.upper():
                    flag_char = flag_data.get("char", "🌍")
                    break
            en_dot = "🟢" if cfg.get("enabled", True) else "🔴"
            kb.append([{"text": f"{flag_char} {en_dot} {cnt_name} ({len(yehub_range_ids(cfg))} Ranges)", "icon_custom_emoji_id": "5780471598922337683", "callback_data": f"yehub_cnt|||{srv}|||{cnt_name}", "style": "primary"}])
        kb.append([{"text": "➕ Add Range", "icon_custom_emoji_id": "5352552689983067014", "callback_data": f"yehub_add_rng|||{srv}", "style": "success"},
                   {"text": "➖ Remove Range", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"yehub_rm_list|||{srv}", "style": "danger"}])
        kb.append([{"text": "🪄 Add Country (auto-detect from number)", "icon_custom_emoji_id": "5352552689983067014", "callback_data": f"yehub_add_cnt_auto|||{srv}", "style": "success"}])
        kb.append([{"text": "➕ Add Country Manually", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"yehub_add_cnt|||{srv}", "style": "primary"}])
        kb.append([{"text": "🗑 Delete Service", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"yehub_del_srv|||{srv}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_yehub_srv", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"🌍 <b>{srv} Countries</b>\nManage countries + Range ID for this YEHUB service:"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("yehub_add_cnt_auto|||"):
        srv = data.split("|||", 1)[1]
        user_states[chat_id] = "wait_yehub_cnt_auto"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send a <b>full example number</b> for <b>{srv}</b> (e.g. <code>8801712345678</code>) — country will be auto-detected from it:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"yehub_srv|||{srv}", "style": "danger"}]]})

    elif data.startswith("yehub_add_cnt|||"):
        srv = data.split("|||", 1)[1]
        user_states[chat_id] = "wait_yehub_cnt_name"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the <b>Country Name</b> for <b>{srv}</b>:\n<i>Example: India</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"yehub_srv|||{srv}", "style": "danger"}]]})

    elif data.startswith("yehub_cnt|||"):
        _, srv, cnt = data.split("|||", 2)
        cfg = bot_settings.get("yehub_services", {}).get(srv, {}).get(cnt, {})
        en_status = "🟢 Enabled" if cfg.get("enabled", True) else "🔴 Disabled"
        toggle_text = "🔴 Disable" if cfg.get("enabled", True) else "🟢 Enable"
        ids = yehub_range_ids(cfg)
        kb = []
        for r in ids:
            kb.append([{"text": f"❌ {r}" + (" (main)" if r == ids[0] else ""), "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"yehub_dr|||{srv}|||{cnt}|||{_rng_crc(cnt, r)}", "style": "danger"}])
        kb.append([{"text": "➕ Add Range ID", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"yehub_addr|||{srv}|||{cnt}", "style": "success"}])
        kb.append([{"text": "✏️ Edit Main Range ID", "icon_custom_emoji_id": "5395444784611480792", "callback_data": f"yehub_edit_range|||{srv}|||{cnt}", "style": "primary"}])
        kb.append([{"text": toggle_text, "icon_custom_emoji_id": "5192812028632274956" if not cfg.get("enabled", True) else "5318840353510408444", "callback_data": f"yehub_toggle_cnt|||{srv}|||{cnt}", "style": "primary"}])
        kb.append([{"text": "🗑 Delete Country", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"yehub_del_cnt|||{srv}|||{cnt}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"yehub_srv|||{srv}", "style": "primary"}])
        rl = "\n".join(f"• <code>{html.escape(r)}</code>" for r in ids) or "<i>No ranges</i>"
        edit_message(chat_id, msg_id, render_body_text(f"📱 <b>{srv} → {cnt}</b>\n\nStatus: {en_status}\n<b>Ranges ({len(ids)}):</b>\n{rl}\n\n<i>কোনো range-এ ট্যাপ করলে সেটা মুছে যাবে।</i>"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("yehub_addr|||"):
        _, srv, cnt = data.split("|||", 2)
        user_states[chat_id] = "wait_yehub_addr"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv, "cnt": cnt}
        edit_message(chat_id, msg_id, render_body_text(f"📝 <b>{srv} → {cnt}</b>-এর জন্য নতুন <b>Range ID</b> পাঠান (একবারে একটা):\n<i>Example: 123456</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"yehub_cnt|||{srv}|||{cnt}", "style": "danger"}]]})

    elif data.startswith("yehub_dr|||"):
        _, srv, cnt, crc = data.split("|||", 3)
        hit = [r for r in yehub_range_ids(bot_settings.get("yehub_services", {}).get(srv, {}).get(cnt)) if _rng_crc(cnt, r) == crc]
        res = remove_range_from("yh", srv, cnt, hit[0]) if hit else "missing"
        answer_callback(call["id"], {"removed": f"✅ Range {hit[0] if hit else ''} মুছে গেছে!", "last": "❌ এটাই শেষ range — Country Delete করুন।", "missing": "⚠️ Range পাওয়া যায়নি (লিস্ট বদলে গেছে)।"}[res], show_alert=True)
        handle_callback({"message": call["message"], "data": f"yehub_cnt|||{srv}|||{cnt}", "id": "internal"})

    elif data.startswith("yehub_edit_range|||"):
        _, srv, cnt = data.split("|||", 2)
        user_states[chat_id] = "wait_yehub_range_id"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv, "cnt": cnt}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the <b>Range ID</b> for <b>{srv} → {cnt}</b>:\n<i>Example: 123456</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"yehub_cnt|||{srv}|||{cnt}", "style": "danger"}]]})

    elif data.startswith("yehub_toggle_cnt|||"):
        _, srv, cnt = data.split("|||", 2)
        if srv in bot_settings.get("yehub_services", {}) and cnt in bot_settings["yehub_services"][srv]:
            cfg = bot_settings["yehub_services"][srv][cnt]
            cfg["enabled"] = not cfg.get("enabled", True)
            save_db()
        handle_callback({"message": call["message"], "data": f"yehub_cnt|||{srv}|||{cnt}", "id": "internal"})

    elif data.startswith("yehub_del_srv|||"):
        srv = data.split("|||", 1)[1]
        if srv in bot_settings.get("yehub_services", {}):
            del bot_settings["yehub_services"][srv]
            cleanup_rewards(srv)
            save_db()
        answer_callback(call["id"], f"✅ Service {srv} deleted!", show_alert=True)
        handle_callback({"message": call["message"], "data": "manage_yehub_srv", "id": "internal"})

    elif data.startswith("yehub_del_cnt|||"):
        _, srv, cnt = data.split("|||", 2)
        if srv in bot_settings.get("yehub_services", {}) and cnt in bot_settings["yehub_services"][srv]:
            del bot_settings["yehub_services"][srv][cnt]
            cleanup_rewards(srv, cnt)
            save_db()
        answer_callback(call["id"], f"✅ Country {cnt} deleted!", show_alert=True)
        handle_callback({"message": call["message"], "data": f"yehub_srv|||{srv}", "id": "internal"})

    elif data.startswith(("nx_rm_list|||", "vx_rm_list|||", "yehub_rm_list|||")):
        pref, srv = data.split("|||", 1)
        store = {"nx_rm_list": "nx", "vx_rm_list": "vx", "yehub_rm_list": "yh"}[pref]
        back = {"nx": f"nx_srv|||{srv}", "vx": f"vx_srv|||{srv}", "yh": f"yehub_srv|||{srv}"}[store]
        items = service_range_list(store, srv)
        kb = []
        flags_db = bot_settings.get("premium_flags", {})
        for i, (cnt, r) in enumerate(items[:90]):
            flag_char = "🌍"
            for fd in flags_db.values():
                nm = fd.get("name", "").upper()
                if cnt.upper() == fd.get("iso", "").upper() or cnt.upper() == nm or (nm and (cnt.upper() in nm or nm in cnt.upper())):
                    flag_char = fd.get("char", "🌍"); break
            kb.append([{"text": f"❌ {flag_char} {cnt} · {r}", "callback_data": f"{pref.replace('_rm_list', '_rmi')}|||{srv}|||{i}|||{_rng_crc(cnt, r)}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": back, "style": "primary"}])
        body = f"➖ <b>Remove Range — {srv}</b> ({RANGE_STORES[store][1]})\n\nযে range মুছতে চান সেটায় ট্যাপ করুন:" if items else f"➖ <b>Remove Range — {srv}</b>\n\n<i>এই service-এ কোনো range নেই।</i>"
        edit_message(chat_id, msg_id, render_body_text(body), reply_markup={"inline_keyboard": kb})

    elif data.startswith(("nx_rmi|||", "vx_rmi|||", "yehub_rmi|||")):
        pref, srv, idx, crc = data.split("|||", 3)
        store = {"nx_rmi": "nx", "vx_rmi": "vx", "yehub_rmi": "yh"}[pref]
        items = service_range_list(store, srv)
        hit = items[int(idx)] if idx.isdigit() and int(idx) < len(items) and _rng_crc(*items[int(idx)]) == crc else None
        if hit is None:   # লিস্ট বদলে গেছে — ভুল range মুছে ফেলার ঝুঁকি না নিয়ে নতুন লিস্ট দেখানো হয়
            answer_callback(call["id"], "⚠️ লিস্ট বদলে গেছে, নতুন লিস্ট দেখানো হচ্ছে।", show_alert=True)
        else:
            res = remove_range_from(store, srv, hit[0], hit[1])
            answer_callback(call["id"], {"removed": f"✅ {hit[0]} · {hit[1]} মুছে গেছে!", "last": "❌ এটা এই country-র শেষ range — Country Delete করুন।", "missing": "⚠️ Range পাওয়া যায়নি।"}[res], show_alert=True)
        handle_callback({"message": call["message"], "data": f"{pref.replace('_rmi', '_rm_list')}|||{srv}", "id": "internal"})

    elif data.startswith("yehub_add_rng|||"):
        srv = data.split("|||", 1)[1]
        user_states[chat_id] = "wait_yehub_rng_new"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv}
        edit_message(chat_id, msg_id, render_body_text(f"📝 <b>{srv}</b>-এর জন্য নতুন <b>Range ID</b> পাঠান (একবারে একটা):\n<i>Example: 123456</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"yehub_srv|||{srv}", "style": "danger"}]]})

    elif data.startswith("rp|||"):
        # 📍 Range কোন country-তে যাবে সেটা বাছাই (country auto-detect না হলে, বা YEHUB-এ)
        _, store, which = data.split("|||", 2)
        pend = temp_data.get(chat_id, {}).get("rp")
        if not pend or pend.get("store") != store:
            answer_callback(call["id"], "⚠️ সেশন শেষ — আবার Add Range চাপুন।", show_alert=True)
            return
        srv, rng = pend["srv"], pend["range"]
        back = {"nx": f"nx_srv|||{srv}", "vx": f"vx_srv|||{srv}", "yh": f"yehub_srv|||{srv}"}[store]
        if which == "new":
            user_states[chat_id] = "wait_rp_newcnt"
            edit_message(chat_id, msg_id, render_body_text(f"🌍 <b>{srv}</b> → <code>{html.escape(rng)}</code>\n\nনতুন Country-র <b>পুরো নাম</b> পাঠান (যেমন Bangladesh):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": back, "style": "danger"}]]})
            return
        cl = pend.get("countries", [])
        if not which.isdigit() or int(which) >= len(cl):
            answer_callback(call["id"], "⚠️ Country পাওয়া যায়নি।", show_alert=True)
            return
        cnt = cl[int(which)]
        res = add_range_to(store, srv, cnt, rng)
        temp_data.pop(chat_id, None); user_states.pop(chat_id, None)
        answer_callback(call["id"], f"✅ {cnt} · {rng} যোগ হয়েছে!" if res == "added" else f"ℹ️ {rng} আগে থেকেই আছে।", show_alert=True)
        handle_callback({"message": call["message"], "data": back, "id": "internal"})

    elif data.startswith("manage_yehub_srv_"):
        # Panel-specific YEHUB services (from panel_config_keyboard button)
        idx = int(data.split("_")[3])
        handle_callback({"message": call["message"], "data": "manage_yehub_srv", "id": call["id"]})

    elif data == "nexa_control":
        edit_message(chat_id, msg_id, render_body_text(f"🌐 <b>Nexa Control Panel</b>\n\nTotal API Keys: {len(bot_settings.get('nexa_keys', []))}\nManage your Nexa API Keys below:"), reply_markup=nexa_control_keyboard())

    elif data == "add_nexa_key":
        user_states[chat_id] = "wait_for_add_nexa_key"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the new Nexa API Key (e.g. nxa_...):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "nexa_control", "style": "danger"}]]})

    elif data == "view_nexa_keys":
        kb = []
        for idx, key in enumerate(bot_settings.get("nexa_keys", [])):
            safe_name = key[:10] + "..." if len(key)>10 else key
            kb.append([{"text": f"Delete {safe_name}", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"del_nxa_{idx}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "nexa_control", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text("🗑 <b>Select Nexa Key to Delete:</b>"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("del_nxa_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings.get("nexa_keys", [])):
            del bot_settings["nexa_keys"][idx]
            save_db()
            answer_callback(call["id"], "✅ Nexa Key Deleted!", show_alert=True)
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "view_nexa_keys", "id": call["id"]})

    elif data == "nexa_search_country":
        kb = []
        for idx, c in enumerate(bot_settings.get("search_countries", [])):
            kb.append([{"text": f"Delete {c}", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"del_sc_{idx}", "style": "danger"}])
        kb.append([{"text": "Add Country Code", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "add_search_country", "style": "success"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "nexa_control", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text("🌍 <b>Allowed Search Countries:</b>\nOnly these country codes will be allowed in Search Number."), reply_markup={"inline_keyboard": kb})

    elif data == "add_search_country":
        user_states[chat_id] = "wait_for_add_sc"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the Country Code (e.g. 880 or 92):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "nexa_search_country", "style": "danger"}]]})

    elif data.startswith("del_sc_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings.get("search_countries", [])):
            del bot_settings["search_countries"][idx]
            save_db()
            answer_callback(call["id"], "✅ Country Deleted!", show_alert=True)
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "nexa_search_country", "id": call["id"]})

    elif data == "manage_nexa_srv":
        kb = []
        srvs = bot_settings.get("nexa_services", {})
        apps_db = bot_settings.get("premium_apps", {})
        for srv in srvs:
            emoji_id = "5257969839313526622"
            for app_key, app_data in apps_db.items():
                if srv.upper() == app_key or srv.upper() in app_key or app_key in srv.upper():
                    if str(app_data.get("id", "")).isdigit():
                        emoji_id = app_data["id"]
                        break
            kb.append([{"text": f"{srv}", "icon_custom_emoji_id": emoji_id, "callback_data": f"nx_srv|||{srv}", "style": "primary"}])
        kb.append([{"text": "Add New Service", "icon_custom_emoji_id": "5420323438508155202", "callback_data": "nx_add_srv", "style": "success"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "nexa_control", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text("📦 <b>Nexa Services Manager</b>\nManage your API-based dynamic services below:"), reply_markup={"inline_keyboard": kb})

    elif data == "nx_add_srv":
        user_states[chat_id] = "wait_nx_srv_name"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Enter Service Name (e.g. TELEGRAM):"), reply_markup=get_cancel_kb())

    elif data.startswith("nx_srv|||"):
        srv = data.split("|||", 1)[1]
        kb = []
        countries = bot_settings.get("nexa_services", {}).get(srv, {})
        flags_db = bot_settings.get("premium_flags", {})
        for c in countries:
            emoji_id = "5780471598922337683"
            flag_char = "🌍"
            for flag_code, flag_data in flags_db.items():
                iso = flag_data.get("iso", "").upper()
                name = flag_data.get("name", "").upper()
                if c.upper() == iso or c.upper() == name or c.upper() in name or name in c.upper():
                    if str(flag_data.get("id", "")).isdigit():
                        emoji_id = flag_data["id"]
                    flag_char = flag_data.get("char", "🌍")
                    break
            kb.append([{"text": f"{flag_char} {c} ({len(countries[c])} Ranges)", "icon_custom_emoji_id": emoji_id, "callback_data": f"nx_cnt|||{srv}|||{c}", "style": "primary"}])
        kb.append([{"text": "➕ Add Range", "icon_custom_emoji_id": "5352552689983067014", "callback_data": f"nx_add_range_auto|||{srv}", "style": "success"},
                   {"text": "➖ Remove Range", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"nx_rm_list|||{srv}", "style": "danger"}])
        kb.append([{"text": "Add Country Manually", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"nx_add_cnt|||{srv}", "style": "primary"}])
        kb.append([{"text": "Delete Service", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"nx_del_srv|||{srv}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_nexa_srv", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"📂 <b>Service: {srv}</b>\nManage countries for this service:"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("nx_add_range_auto|||"):
        srv = data.split("|||", 1)[1]
        user_states[chat_id] = "wait_nx_range_auto"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send a <b>full example number</b> or prefix for <b>{srv}</b> (e.g. <code>8801712345678</code>, <code>+8801712</code>) — country will be auto-detected from it:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"nx_srv|||{srv}", "style": "danger"}]]})

    elif data.startswith("nx_add_cnt|||"):
        srv = data.split("|||", 1)[1]
        user_states[chat_id] = "wait_nx_cnt_name"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv}
        edit_message(chat_id, msg_id, render_body_text(f"🌍 Enter Country Name for <b>{srv}</b> (e.g. BD, INDIA):"), reply_markup=get_cancel_kb())

    elif data.startswith("nx_cnt|||"):
        _, srv, cnt = data.split("|||", 2)
        ranges = bot_settings.get("nexa_services", {}).get(srv, {}).get(cnt, [])
        
        kb = []
        row = []
        for r in ranges:
            row.append({"text": f"Delete {r}", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"nx_dr|||{srv}|||{cnt}|||{r}", "style": "danger"})
            if len(row) == 2:
                kb.append(row)
                row = []
        if row: kb.append(row)
        
        kb.append([{"text": "Add Range", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"nx_addr|||{srv}|||{cnt}", "style": "success"}])
        kb.append([{"text": "Delete Entire Country", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"nx_del_cnt|||{srv}|||{cnt}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"nx_srv|||{srv}", "style": "primary"}])
        
        txt = f"📍 <b>Service: {srv} | Country: {cnt}</b>\n\n<b>Total Ranges:</b> {len(ranges)}\n<i>Click on a range below to delete it, or add a new one.</i>"
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("nx_addr|||"):
        _, srv, cnt = data.split("|||", 2)
        user_states[chat_id] = "wait_nx_addr"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv, "cnt": cnt}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the new Range for <b>{cnt}</b> (e.g. 88017):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"nx_cnt|||{srv}|||{cnt}", "style": "danger"}]]})

    elif data.startswith("nx_dr|||"):
        _, srv, cnt, rng = data.split("|||", 3)
        if rng in bot_settings.get("nexa_services", {}).get(srv, {}).get(cnt, []):
            bot_settings["nexa_services"][srv][cnt].remove(rng)
            save_db()
            answer_callback(call["id"], f"✅ Range {rng} deleted!", show_alert=True)
        handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"nx_cnt|||{srv}|||{cnt}", "id": call["id"]})

    elif data.startswith("nx_del_srv|||"):
        srv = data.split("|||", 1)[1]
        if srv in bot_settings.get("nexa_services", {}): del bot_settings["nexa_services"][srv]
        cleanup_rewards(srv)
        save_db()
        handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_nexa_srv", "id": call["id"]})

    elif data.startswith("nx_del_cnt|||"):
        _, srv, cnt = data.split("|||", 2)
        if cnt in bot_settings.get("nexa_services", {}).get(srv, {}): del bot_settings["nexa_services"][srv][cnt]
        cleanup_rewards(srv, cnt)
        save_db()
        handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"nx_srv|||{srv}", "id": call["id"]})

    elif data == "manage_fj":
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['link']} <b>FORCE JOIN SYSTEM</b>\nManage channels/groups below:"), reply_markup=fj_settings_keyboard())

    elif data == "toggle_fj":
        bot_settings["fj_on"] = not bot_settings["fj_on"]
        save_db()
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['link']} <b>FORCE JOIN SYSTEM</b>\nManage channels/groups below:"), reply_markup=fj_settings_keyboard())

    elif data == "add_fj":
        user_states[chat_id] = "wait_for_add_fj"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 <b>Channel ya Group Add Karein</b>\n\n✅ Bot pehle se channel/group mein admin hona chahiye!\n\nBhejein koi bhi ek:\n• Username: <code>@channelname</code>\n• Public Link: <code>https://t.me/channelname</code>\n• Numeric ID: <code>-1001234567890</code>\n\n🔄 Bot auto-detect karega Channel/Group aur Private/Public!"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_fj", "style": "danger"}]]})

    elif data.startswith("del_fj_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["fj_channels"]):
            removed = bot_settings["fj_channels"][idx]
            info = _get_fj_info(removed)
            del bot_settings["fj_channels"][idx]
            save_db()
            answer_callback(call["id"], f"✅ {info.get('title', 'Item')} deleted!", show_alert=True)
            edit_message(chat_id, msg_id, render_body_text(f"{PEM['link']} <b>FORCE JOIN SYSTEM</b>\nManage channels/groups below:"), reply_markup=fj_settings_keyboard())

    elif data == "manage_admins":
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['user']} <b>ADMIN MANAGEMENT</b>\nManage your bot admins below:"), reply_markup=admin_settings_keyboard())

    elif data == "add_adm":
        user_states[chat_id] = "wait_for_add_adm"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the User ID of the new Admin:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_admins", "style": "danger"}]]})

    elif data.startswith("del_adm_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["admins"]):
            del bot_settings["admins"][idx]
            save_db()
            answer_callback(call["id"], "✅ Admin deleted!", show_alert=True)
            edit_message(chat_id, msg_id, render_body_text(f"{PEM['user']} <b>ADMIN MANAGEMENT</b>\nManage your bot admins below:"), reply_markup=admin_settings_keyboard())

    # ==========================================
    # 🎨 Group Post Format (admin only)
    # ==========================================
    elif data.startswith("grpfmt") and not is_admin(chat_id):
        answer_callback(call["id"], "❌ Admins only!", show_alert=True)

    elif data == "grpfmt":
        edit_message(chat_id, msg_id, group_fmt_menu_text(), reply_markup=group_fmt_menu_kb())

    elif data == "grpfmt_default":
        bot_settings.setdefault("group_format", {})["mode"] = "default"
        save_db()
        answer_callback(call["id"], "✅ Default format is active", show_alert=False)
        edit_message(chat_id, msg_id, group_fmt_menu_text(), reply_markup=group_fmt_menu_kb())

    elif data == "grpfmt_custom":
        cfg = group_fmt_cfg()
        if not cfg["text"]:
            answer_callback(call["id"], "❌ No custom format saved yet. Apply Style 2 or edit the text first.", show_alert=True)
        else:
            bot_settings.setdefault("group_format", {})["mode"] = "custom"
            save_db()
            answer_callback(call["id"], "✅ Custom format is active", show_alert=False)
            edit_message(chat_id, msg_id, group_fmt_menu_text(), reply_markup=group_fmt_menu_kb())

    elif data.startswith("grpfmt_preset_"):
        pr = GROUP_FMT_PRESETS.get(data[len("grpfmt_preset_"):])
        if pr:
            bot_settings["group_format"] = {"mode": "custom", "text": pr["text"], "layout": pr["layout"]}
            save_db()
            answer_callback(call["id"], f"✅ {pr['label']} applied (you can still edit it)", show_alert=False)
        edit_message(chat_id, msg_id, group_fmt_menu_text(), reply_markup=group_fmt_menu_kb())

    elif data in ("grpfmt_edit_text", "grpfmt_edit_layout"):
        is_text = data == "grpfmt_edit_text"
        user_states[chat_id] = "wait_grpfmt_text" if is_text else "wait_grpfmt_layout"
        temp_data[chat_id] = {"msg_id": msg_id}
        names = " ".join("{" + k + "}" for k, _ in GROUP_FMT_VARS)
        if is_text:
            body = ("📝 Send the new <b>post text</b>.\n\nPlaceholders:\n<code>" + html.escape(names) + "</code>\n\n"
                    "Allowed tags: &lt;b&gt; &lt;i&gt; &lt;u&gt; &lt;s&gt; &lt;code&gt; &lt;pre&gt; &lt;blockquote&gt; &lt;a&gt;. Premium emoji: paste it directly, or write it by ID as <code>{e:5368324170671202286}</code>.\n\n"
                    "<b>Example:</b>\n<pre>" + html.escape(GROUP_FMT_PRESETS["style2"]["text"]) + "</pre>")
        else:
            body = ("📝 Send the new <b>buttons layout</b>.\n\n<pre>" + html.escape(GROUP_FMT_BUTTONS_HELP) + "</pre>\n\n"
                    "<b>Example:</b>\n<pre>" + html.escape(GROUP_FMT_PRESETS["style2"]["layout"]) + "</pre>")
        edit_message(chat_id, msg_id, body, reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "grpfmt", "style": "danger"}]]})

    elif data == "grpfmt_help":
        names = "\n".join(f"<code>{{{k}}}</code> - {html.escape(d)}" for k, d in GROUP_FMT_VARS)
        edit_message(chat_id, msg_id, "❓ <b>Group Post Format - Help</b>\n\n<b>Text placeholders:</b>\n" + names + "\n\n<b>Buttons:</b>\n<pre>" + html.escape(GROUP_FMT_BUTTONS_HELP) + "</pre>",
                     reply_markup={"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "grpfmt", "style": "primary"}]]})

    elif data == "grpfmt_preview":
        _num = "+23762305666"
        _, _iso = get_flag_and_code(_num)
        _an, _ah = get_service_info_html("FACEBOOK", "Facebook: Your code is 723005")
        _t, _kb = build_group_post(_num, mask_number(_num, user_id=chat_id), _iso, _an, _ah, "Facebook: Your code is 723005", "723005", "#EN", {"buttons": []})
        send_message(chat_id, _t, reply_markup={"inline_keyboard": _kb})
        answer_callback(call["id"], "👁 Preview sent below", show_alert=False)

    # ==========================================
    # 📣 Upload Broadcast Format (admin only)
    # ==========================================
    # ==========================================
    # 🔤 Text Emojis (admin only)
    # ==========================================
    elif (data == "txt_emoji" or data.startswith("txt_emoji_")) and not is_admin(chat_id):
        answer_callback(call["id"], "❌ Admins only!", show_alert=True)

    elif data == "txt_emoji":
        _t, _k = txt_emoji_menu()
        edit_message(chat_id, msg_id, _t, reply_markup=_k)

    elif data == "txt_emoji_add":
        user_states[chat_id] = "wait_txt_emoji"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text(
            "📝 Send the emoji to change. Any of these:\n\n"
            "• a <b>premium emoji</b> alone (it replaces the normal emoji it looks like)\n"
            "• <code>⏳</code> + a premium emoji (normal emoji first)\n"
            "• <code>⏳ 5368324170671202286</code> (normal emoji + premium ID)\n"
            "• <code>⏳ -</code> to keep that emoji plain"),
            reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "txt_emoji", "style": "danger"}]]})

    elif data.startswith("txt_emoji_del|||"):
        ch = data.split("|||", 1)[1]
        if (bot_settings.get("custom_body_emojis") or {}).pop(ch, None) is not None:
            save_db()
        _t, _k = txt_emoji_menu()
        edit_message(chat_id, msg_id, _t, reply_markup=_k)

    elif data == "txt_emoji_reset":
        bot_settings["custom_body_emojis"] = {}
        save_db()
        answer_callback(call["id"], "♻️ Back to the built-in emojis", show_alert=False)
        _t, _k = txt_emoji_menu()
        edit_message(chat_id, msg_id, _t, reply_markup=_k)

    elif data == "txt_emoji_defaults":
        lines = [f"{ch} <code>{eid}</code>" for ch, eid in sorted(GLOBAL_BODY_EMOJIS.items())]
        edit_message(chat_id, msg_id, "📋 <b>Built-in text emojis</b>\n\n" + "\n".join(lines),
                     reply_markup={"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "txt_emoji", "style": "primary"}]]})

    elif data.startswith("bcx|"):
        # Broadcast / OTP-receive action button -> behave exactly like the main-menu button or command
        bcx_msg_text = bcx_text(data[4:])
        answer_callback(call["id"])
        if bcx_msg_text:
            handle_message({"chat": {"id": chat_id, "type": "private"}, "from": call.get("from") or {"id": chat_id},
                            "message_id": 0, "text": bcx_msg_text})

    elif (data == "ubc" or data.startswith("ubc_")) and not is_admin(chat_id):
        answer_callback(call["id"], "❌ Admins only!", show_alert=True)

    elif data == "ubc":
        edit_message(chat_id, msg_id, ubc_menu_text(), reply_markup=ubc_menu_kb())

    elif data in ("ubc_default", "ubc_off"):
        bot_settings.setdefault("upload_broadcast", {})["mode"] = "default" if data == "ubc_default" else "off"
        save_db()
        answer_callback(call["id"], "✅ Default format is active" if data == "ubc_default" else "✅ Upload broadcast is OFF", show_alert=False)
        edit_message(chat_id, msg_id, ubc_menu_text(), reply_markup=ubc_menu_kb())

    elif data == "ubc_custom":
        if not ubc_cfg()["text"]:
            answer_callback(call["id"], "❌ No custom message saved yet. Apply the Starter or edit the text first.", show_alert=True)
        else:
            bot_settings.setdefault("upload_broadcast", {})["mode"] = "custom"
            save_db()
            answer_callback(call["id"], "✅ Custom format is active", show_alert=False)
            edit_message(chat_id, msg_id, ubc_menu_text(), reply_markup=ubc_menu_kb())

    elif data.startswith("ubc_preset_"):
        pr = UBC_PRESETS.get(data[len("ubc_preset_"):])
        if pr:
            bot_settings["upload_broadcast"] = {"mode": "custom", "text": pr["text"], "layout": pr["layout"]}
            save_db()
            answer_callback(call["id"], f"✅ {pr['label']} applied (you can still edit it)", show_alert=False)
        edit_message(chat_id, msg_id, ubc_menu_text(), reply_markup=ubc_menu_kb())

    elif data in ("ubc_edit_text", "ubc_edit_layout"):
        is_text = data == "ubc_edit_text"
        user_states[chat_id] = "wait_ubc_text" if is_text else "wait_ubc_layout"
        temp_data[chat_id] = {"msg_id": msg_id}
        if is_text:
            names = " ".join("{" + k + "}" for k, _ in UBC_VARS)
            body = ("📝 Send the new <b>broadcast text</b>.\n\nPlaceholders:\n<code>" + html.escape(names) + "</code>\n\n"
                    "Allowed tags: &lt;b&gt; &lt;i&gt; &lt;u&gt; &lt;s&gt; &lt;code&gt; &lt;pre&gt; &lt;blockquote&gt; &lt;a&gt;. Premium emoji: paste it directly, or write it by ID as <code>{e:5368324170671202286}</code>.\n\n"
                    "<b>Example:</b>\n<pre>" + html.escape(UBC_PRESETS["starter"]["text"]) + "</pre>")
        else:
            body = ("📝 Send the new <b>buttons layout</b> (send <code>-</code> for no buttons).\n\n<pre>" + html.escape(UBC_BUTTONS_HELP) + "</pre>\n\n"
                    "<b>Example:</b>\n<pre>" + html.escape(UBC_PRESETS["starter"]["layout"]) + "</pre>")
        edit_message(chat_id, msg_id, body, reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "ubc", "style": "danger"}]]})

    elif data == "ubc_help":
        names = "\n".join(f"<code>{{{k}}}</code> - {html.escape(d)}" for k, d in UBC_VARS)
        edit_message(chat_id, msg_id, "❓ <b>Upload Broadcast - Help</b>\n\n<b>Text placeholders:</b>\n" + names + "\n\n<b>Buttons:</b>\n<pre>" + html.escape(UBC_BUTTONS_HELP) + "</pre>",
                     reply_markup={"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "ubc", "style": "primary"}]]})

    elif data == "ubc_preview":
        _nums = ["+8801712345678"] * 250
        _c = ubc_custom("WhatsApp", "Bangladesh", _nums, 0.15)
        if ubc_cfg()["mode"] == "off":
            answer_callback(call["id"], "Upload broadcast is OFF - nothing will be sent.", show_alert=True)
        elif _c:
            send_message(chat_id, _c[0], reply_markup={"inline_keyboard": _c[1]} if _c[1] else None)
            answer_callback(call["id"], "👁 Preview sent below", show_alert=False)
        else:
            send_message(chat_id, ubc_default_text("WhatsApp", "Bangladesh", _nums, 0.15))
            answer_callback(call["id"], "👁 Preview sent below", show_alert=False)

    # ==========================================
    # 📥 OTP Receive (inbox) Format (admin only)
    # ==========================================
    elif (data == "ibx" or data.startswith("ibx_")) and not is_admin(chat_id):
        answer_callback(call["id"], "❌ Admins only!", show_alert=True)

    elif data == "ibx":
        edit_message(chat_id, msg_id, ibx_menu_text(), reply_markup=ibx_menu_kb())

    elif data == "ibx_default":
        bot_settings.setdefault("inbox_format", {})["mode"] = "default"
        save_db()
        answer_callback(call["id"], "✅ Default format is active", show_alert=False)
        edit_message(chat_id, msg_id, ibx_menu_text(), reply_markup=ibx_menu_kb())

    elif data == "ibx_custom":
        if not ibx_cfg()["text"]:
            answer_callback(call["id"], "❌ No custom format saved yet. Apply Style 2 or edit the text first.", show_alert=True)
        else:
            bot_settings.setdefault("inbox_format", {})["mode"] = "custom"
            save_db()
            answer_callback(call["id"], "✅ Custom format is active", show_alert=False)
            edit_message(chat_id, msg_id, ibx_menu_text(), reply_markup=ibx_menu_kb())

    elif data.startswith("ibx_preset_"):
        pr = IBX_PRESETS.get(data[len("ibx_preset_"):])
        if pr:
            bot_settings["inbox_format"] = {"mode": "custom", "text": pr["text"], "layout": pr["layout"]}
            save_db()
            answer_callback(call["id"], f"✅ {pr['label']} applied (you can still edit it)", show_alert=False)
        edit_message(chat_id, msg_id, ibx_menu_text(), reply_markup=ibx_menu_kb())

    elif data in ("ibx_edit_text", "ibx_edit_layout"):
        is_text = data == "ibx_edit_text"
        user_states[chat_id] = "wait_ibx_text" if is_text else "wait_ibx_layout"
        temp_data[chat_id] = {"msg_id": msg_id}
        if is_text:
            names = " ".join("{" + k + "}" for k, _ in IBX_VARS)
            body = ("📝 Send the new <b>message text</b>.\n\nPlaceholders:\n<code>" + html.escape(names) + "</code>\n\n"
                    "Allowed tags: &lt;b&gt; &lt;i&gt; &lt;u&gt; &lt;s&gt; &lt;code&gt; &lt;pre&gt; &lt;blockquote&gt; &lt;a&gt;. Premium emoji: paste it directly, or write it by ID as <code>{e:5368324170671202286}</code>.\n\n"
                    "<b>Example:</b>\n<pre>" + html.escape(IBX_PRESETS["style2"]["text"]) + "</pre>")
        else:
            body = ("📝 Send the new <b>buttons layout</b> (send <code>-</code> for the original single copy button).\n\n<pre>" + html.escape(IBX_BUTTONS_HELP) + "</pre>\n\n"
                    "<b>Example:</b>\n<pre>" + html.escape(IBX_PRESETS["style2"]["layout"]) + "</pre>")
        edit_message(chat_id, msg_id, body, reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "ibx", "style": "danger"}]]})

    elif data == "ibx_help":
        names = "\n".join(f"<code>{{{k}}}</code> - {html.escape(d)}" for k, d in IBX_VARS)
        edit_message(chat_id, msg_id, "❓ <b>OTP Receive Format - Help</b>\n\n<b>Text placeholders:</b>\n" + names + "\n\n<b>Buttons:</b>\n<pre>" + html.escape(IBX_BUTTONS_HELP) + "</pre>",
                     reply_markup={"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "ibx", "style": "primary"}]]})

    elif data == "ibx_preview":
        _an, _ah = get_service_info_html("FACEBOOK", "Facebook: Your code is 96994")
        _t, _kb = build_otp_inbox_post(_an, "CM", "+237625541568", 0.0011, "96994", "Facebook: Your code is 96994", "#EN", _ah)
        send_message(chat_id, _t, reply_markup={"inline_keyboard": _kb})
        answer_callback(call["id"], "👁 Preview sent below", show_alert=False)

    elif data == "manage_otp_groups":
        edit_message(chat_id, msg_id, render_body_text("🛡 <b>OTP GROUP MANAGEMENT</b>\nManage settings below:"), reply_markup=otp_groups_list_keyboard())

    elif data == "add_fw":
        user_states[chat_id] = "wait_for_add_fw_id"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the group/channel's Chat ID, @username, or t.me link — any format works:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_otp_groups", "style": "danger"}]]})

    elif data.startswith("manage_fw_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["fw_groups"]):
            grp_id = bot_settings["fw_groups"][idx]["chat_id"]
            edit_message(chat_id, msg_id, render_body_text(f"🛡 <b>Manage Group:</b> {grp_id}"), reply_markup=specific_fw_group_keyboard(idx))

    elif data.startswith("add_fwbtn_"):
        idx = int(data.split("_")[2])
        user_states[chat_id] = "wait_for_add_fw_btn"
        temp_data[chat_id] = {"msg_id": msg_id, "fw_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📝 Send Custom Inline Button format:\n<code>Button Text - https://link.com</code>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"manage_fw_{idx}", "style": "danger"}]]})

    elif data.startswith("del_fwbtn_"):
        parts = data.split("_")
        idx, b_idx = int(parts[2]), int(parts[3])
        if 0 <= idx < len(bot_settings["fw_groups"]):
            if 0 <= b_idx < len(bot_settings["fw_groups"][idx]["buttons"]):
                del bot_settings["fw_groups"][idx]["buttons"][b_idx]
                save_db()
                answer_callback(call["id"], "✅ Button deleted!", show_alert=True)
                edit_message(chat_id, msg_id, render_body_text(f"🛡 <b>Manage Group:</b> {bot_settings['fw_groups'][idx]['chat_id']}"), reply_markup=specific_fw_group_keyboard(idx))

    elif data.startswith("del_fw_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["fw_groups"]):
            del bot_settings["fw_groups"][idx]
            save_db()
            answer_callback(call["id"], "✅ Group deleted!", show_alert=True)
            edit_message(chat_id, msg_id, render_body_text("🛡 <b>OTP GROUP MANAGEMENT</b>\nManage settings below:"), reply_markup=otp_groups_list_keyboard())

    elif data == "edit_otp_link":
        user_states[chat_id] = "wait_for_otp_link"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the new OTP Group Link:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_otp_groups", "style": "danger"}]]})

    elif data == "edit_channel_link":
        user_states[chat_id] = "wait_for_channel_link"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the new CHANNEL Button Link (এটা OTP broadcast এর 'CHANNEL' বাটনে ব্যবহার হবে):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_otp_groups", "style": "danger"}]]})

    elif data == "manage_panels":
        api_count = len([p for p in bot_settings["panels"] if p.get("type") == "API Panel"])
        cpt_count = len([p for p in bot_settings["panels"] if p.get("type", "API Panel") == "Auto Captcha Panel"])
        voltx_count = len([p for p in bot_settings["panels"] if p.get("type") == "VoltX Panel"])
        yehub_count = len([p for p in bot_settings["panels"] if p.get("type") == "YEHUB Panel"])
        multi_count = len([p for p in bot_settings["panels"] if p.get("type") == MULTI_TYPE])
        text = f"{PEM['gear']} <b>Panel Management</b>\n\nSelect which type of panel system you want to manage:"
        kb = {"inline_keyboard": [
            [{"text": f"Manage API Panels ({api_count})", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "manage_api_panels", "style": "primary"}],
            [{"text": f"Manage VoltX Panels ({voltx_count})", "icon_custom_emoji_id": "5420155432272438703", "callback_data": "manage_voltx_panels", "style": "primary"}],
            [{"text": f"Manage YEHUB Panels ({yehub_count})", "icon_custom_emoji_id": "5352877703043258544", "callback_data": "manage_yehub_panels", "style": "primary"}],
            [{"text": f"Manage Multi Panels ({multi_count})", "icon_custom_emoji_id": "5192739271886282680", "callback_data": "manage_multi_panels", "style": "primary"}],
            [{"text": f"Manage Auto Captcha Panels ({cpt_count})", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "manage_cpt_panels", "style": "primary"}],
            [{"text": "Back to System", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
        ]}
        edit_message(chat_id, msg_id, render_body_text(text), reply_markup=kb)

    # ==========================================
    # 🧩 Multi Panel callbacks (admin only)
    # ==========================================
    elif data.startswith(MP_CB_PREFIXES) and not is_admin(chat_id):
        answer_callback(call["id"], "❌ Admins only!", show_alert=True)

    elif data == "add_multi_panel":
        kb = [[{"text": (MULTI_PRESETS[k]["label"] + " template") if k != "custom" else "Custom (blank)", "callback_data": f"mpnew_{k}", "style": "primary"}] for k in MULTI_PRESET_ORDER]
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_multi_panels", "style": "danger"}])
        edit_message(chat_id, msg_id, render_body_text("🧩 <b>Add Multi Panel</b>\n\nChoose a template (it only pre-fills endpoints - you set Base URL / API key yourself), or Custom for any other provider:"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("mpnew_"):
        preset = data[len("mpnew_"):]
        if preset not in MULTI_PRESETS: preset = "custom"
        user_states[chat_id] = "wait_for_panel_name"
        temp_data[chat_id] = {"msg_id": msg_id, "add_type": f"multi:{preset}"}
        edit_message(chat_id, msg_id, render_body_text("📝 Please send the name of the New Provider:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_multi_panels", "style": "danger"}]]})

    elif data.startswith("mpf_"):
        _, s_idx, s_fi = data.split("_")
        idx, fi = int(s_idx), int(s_fi)
        p = bot_settings["panels"][idx]
        f_key, f_label, f_secret = MULTI_FIELDS[fi]
        cur = p.get(f_key, "") or ""
        if f_secret: cur = mask_secret(cur) if cur else "None"
        user_states[chat_id] = "wait_mp_field"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx, "field": f_key}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the new value for <b>{html.escape(f_label)}</b>\n\nCurrent: <code>{html.escape(str(cur) or 'None')}</code>\n\nSend <code>-</code> to clear it."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("mpadv_"):
        idx = int(data.split("_")[1])
        kb = [[{"text": f_label, "callback_data": f"mpf_{idx}_{fi}", "style": "primary"}] for fi, (f_key, f_label, f_secret) in enumerate(MULTI_FIELDS)]
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text("⚙️ <b>Advanced Fields</b>\n\nTap a field to edit it. Placeholders for the GetNum body: <code>{range}</code> (as saved), <code>{rid}</code> (digits only). Key lists are comma separated paths like <code>data.full_number,number</code>."), reply_markup={"inline_keyboard": kb})

    elif data.startswith("mptpl_"):
        idx = int(data.split("_")[1])
        kb = [[{"text": MULTI_PRESETS[k]["label"], "callback_data": f"mptpa_{idx}_{k}", "style": "primary"}] for k in MULTI_PRESET_ORDER]
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text("🧩 <b>Apply Template</b>\n\nThis overwrites Base URL + all endpoint/format fields with the template (your API key stays):"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("mptpa_"):
        _, s_idx, preset = data.split("_", 2)
        idx = int(s_idx)
        p = bot_settings["panels"][idx]
        if multi_apply_preset(p, preset):
            save_db()
            answer_callback(call["id"], "✅ Template applied!", show_alert=True)
        edit_message(chat_id, msg_id, render_body_text(multi_panel_text(p)), reply_markup=panel_config_keyboard(idx))

    elif data.startswith("mphook_") or data.startswith("mphookn_"):
        idx = int(data.split("_")[1])
        p = bot_settings["panels"][idx]
        if data.startswith("mphookn_"):
            p["webhook_secret"] = uuid.uuid4().hex[:20]
            save_db()
            answer_callback(call["id"], "✅ New secret created - update the URL in the panel!", show_alert=True)
        send_message(chat_id, render_body_text("🔗 <b>Webhook URL</b> for <b>" + html.escape(p["name"]) + "</b>\n\nPaste this into the panel (BOT API → Webhook URL):\n\n<code>" +
                                               html.escape(multi_hook_url(p)) + "</code>\n\nTurn the panel <b>ON</b>. Every OTP the panel sends is forwarded to your groups (and to the user who holds that number)."),
                     reply_markup={"inline_keyboard": [[{"text": "Close", "callback_data": "close_msg", "style": "danger"}]]})
        edit_message(chat_id, msg_id, render_body_text(multi_panel_text(p)), reply_markup=panel_config_keyboard(idx))

    elif data.startswith("mps|"):
        pid = data.split("|", 1)[1]
        mp = multi_panel_by_pid(pid)
        if not mp:
            answer_callback(call["id"], "❌ Panel not found!", show_alert=True)
            return
        st = multi_store(pid)
        kb = [[{"text": f"📦 {s_name} ({len(c_map)} countries)", "icon_custom_emoji_id": "5192739271886282680", "callback_data": f"mpsv|{pid}|{s_name}", "style": "primary"}] for s_name, c_map in st.items()]
        kb.append([{"text": "➕ Add Service", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"mpadd|{pid}", "style": "success"}])
        if (mp.get("ranges_path") or "").strip():
            kb.append([{"text": "📥 Import Live Ranges", "icon_custom_emoji_id": "5337132498965010628", "callback_data": f"mplive|{pid}", "style": "primary"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{multi_panel_index(pid)}", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"📦 <b>{html.escape(mp['name'])} - Services Manager</b>\nRanges added here are used only by this panel:"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("mpadd|"):
        pid = data.split("|", 1)[1]
        user_states[chat_id] = "wait_mp_srv_name"
        temp_data[chat_id] = {"msg_id": msg_id, "pid": pid}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the <b>Service Name</b>:\n<i>Example: WhatsApp</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"mps|{pid}", "style": "danger"}]]})

    elif data.startswith("mpsv|"):
        _, pid, srv = data.split("|", 2)
        st = multi_store(pid, False)
        if srv not in st:
            answer_callback(call["id"], "❌ Service not found!", show_alert=True)
            return
        flags_db = bot_settings.get("premium_flags", {})
        kb = []
        for cnt_name, ranges in st[srv].items():
            flag_char = "🌍"
            for _fc, fd in flags_db.items():
                f_iso, f_name = fd.get("iso", "").upper(), fd.get("name", "").upper()
                if cnt_name.upper() == f_iso or cnt_name.upper() == f_name or (f_name and (cnt_name.upper() in f_name or f_name in cnt_name.upper())):
                    flag_char = fd.get("char", "🌍")
                    break
            kb.append([{"text": f"{flag_char} {cnt_name} ({len(ranges)} ranges)", "icon_custom_emoji_id": "5780471598922337683", "callback_data": f"mpcn|{pid}|{srv}|{cnt_name}", "style": "primary"}])
        kb.append([{"text": "➕ Add Range (auto country)", "icon_custom_emoji_id": "5352552689983067014", "callback_data": f"mpaa|{pid}|{srv}", "style": "success"}])
        kb.append([{"text": "➕ Add Country Manually", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"mpac|{pid}|{srv}", "style": "primary"}])
        kb.append([{"text": "🗑 Delete Service", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"mpds|{pid}|{srv}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"mps|{pid}", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"🌍 <b>{html.escape(srv)} Countries</b>"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("mpaa|"):
        _, pid, srv = data.split("|", 2)
        user_states[chat_id] = "wait_mp_range_auto"
        temp_data[chat_id] = {"msg_id": msg_id, "pid": pid, "srv": srv}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send a <b>range/prefix</b> for <b>{html.escape(srv)}</b> exactly as this panel expects it (e.g. <code>22177XXX</code> or <code>88017</code>) - the country is auto-detected from its digits:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"mpsv|{pid}|{srv}", "style": "danger"}]]})

    elif data.startswith("mpac|"):
        _, pid, srv = data.split("|", 2)
        user_states[chat_id] = "wait_mp_cnt_name"
        temp_data[chat_id] = {"msg_id": msg_id, "pid": pid, "srv": srv}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the <b>Country Name</b> for <b>{html.escape(srv)}</b>:\n<i>Example: India</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"mpsv|{pid}|{srv}", "style": "danger"}]]})

    elif data.startswith("mpcn|"):
        _, pid, srv, cnt = data.split("|", 3)
        ranges = multi_store(pid, False).get(srv, {}).get(cnt, [])
        ranges_text = "\n".join([f"• <code>{html.escape(str(r))}</code>" for r in ranges]) if ranges else "<i>No ranges yet</i>"
        kb = [[{"text": f"❌ {r}", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"mpdr|{pid}|{srv}|{cnt}|{r}", "style": "danger"}] for r in ranges]
        kb.append([{"text": "➕ Add Range/Prefix", "icon_custom_emoji_id": "5420323438508155202", "callback_data": f"mpar|{pid}|{srv}|{cnt}", "style": "success"}])
        kb.append([{"text": "🗑 Delete Country", "icon_custom_emoji_id": "5422557736330106570", "callback_data": f"mpdc|{pid}|{srv}|{cnt}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"mpsv|{pid}|{srv}", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"📱 <b>{html.escape(srv)} → {html.escape(cnt)}</b>\n\n{ranges_text}"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("mpar|"):
        _, pid, srv, cnt = data.split("|", 3)
        user_states[chat_id] = "wait_mp_range"
        temp_data[chat_id] = {"msg_id": msg_id, "pid": pid, "srv": srv, "cnt": cnt}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the <b>Number Prefix/Range</b> for <b>{html.escape(cnt)}</b>:\n<i>Example: 88017, 91981XXX</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"mpcn|{pid}|{srv}|{cnt}", "style": "danger"}]]})

    elif data.startswith("mpdr|"):
        _, pid, srv, cnt, rng = data.split("|", 4)
        lst = multi_store(pid, False).get(srv, {}).get(cnt)
        if lst is not None and rng in lst:
            lst.remove(rng)
            save_db()
        answer_callback(call["id"], f"✅ Range {rng} deleted!", show_alert=True)
        handle_callback({"message": call["message"], "data": f"mpcn|{pid}|{srv}|{cnt}", "id": "internal"})

    elif data.startswith("mpds|"):
        _, pid, srv = data.split("|", 2)
        st = multi_store(pid, False)
        if srv in st:
            del st[srv]
            cleanup_rewards(srv)
            save_db()
        answer_callback(call["id"], f"✅ Service {srv} deleted!", show_alert=True)
        handle_callback({"message": call["message"], "data": f"mps|{pid}", "id": "internal"})

    elif data.startswith("mpdc|"):
        _, pid, srv, cnt = data.split("|", 3)
        st = multi_store(pid, False)
        if srv in st and cnt in st[srv]:
            del st[srv][cnt]
            cleanup_rewards(srv, cnt)
            save_db()
        answer_callback(call["id"], f"✅ Country {cnt} deleted!", show_alert=True)
        handle_callback({"message": call["message"], "data": f"mpsv|{pid}|{srv}", "id": "internal"})

    elif data.startswith(("mplive|", "mplb|")):
        pid = data.split("|", 1)[1]
        mp = multi_panel_by_pid(pid)
        if not mp:
            answer_callback(call["id"], "❌ Panel not found!", show_alert=True)
            return
        edit_message(chat_id, msg_id, render_body_text("⏳ <i>Loading the panel's live services...</i>"))
        svcs, err = multi_live_catalog(mp, force=data.startswith("mplive|"))
        if err or not svcs:
            res_text = f"❌ <b>Import failed</b>\n<code>{html.escape(str(err or 'No live range with a detectable country was found'))}</code>"
            edit_message(chat_id, msg_id, render_body_text(res_text), reply_markup={"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{multi_panel_index(pid)}", "style": "primary"}]]})
            return
        txt, kb = _mp_live_services_view(mp, svcs)
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup=kb)

    elif data.startswith("mpls|"):
        _, pid, si, pg = (data.split("|") + ["0"])[:4]
        mp = multi_panel_by_pid(pid)
        svcs, err = multi_live_catalog(mp) if mp else (None, "Panel not found")
        if not svcs or not (0 <= int(si) < len(svcs)):
            answer_callback(call["id"], "List changed - open Import again", show_alert=True)
            return
        txt, kb = _mp_live_ranges_view(mp, svcs, int(si), int(pg))
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup=kb)

    elif data.startswith("mplr|"):
        _, pid, si, ri = data.split("|")
        mp = multi_panel_by_pid(pid)
        svcs, err = multi_live_catalog(mp) if mp else (None, "Panel not found")
        try:
            sv = svcs[int(si)]
            rg = sv["ranges"][int(ri)]
        except Exception:
            answer_callback(call["id"], "List changed - open Import again", show_alert=True)
            return
        r_ = multi_add_live_item(pid, sv.get("target") or sv["name"], rg["range"])
        if r_ == "added":
            rg["exists"] = True
            save_db()
            answer_callback(call["id"], f"✅ Added {rg['range']} ({rg['country']}) → {sv.get('target') or sv['name']}")
        elif r_ == "exists":
            answer_callback(call["id"], "Already added")
        else:
            answer_callback(call["id"], "Country not detected for this range", show_alert=True)
        txt, kb = _mp_live_ranges_view(mp, svcs, int(si), int(ri) // _MP_LIVE_PAGE)
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup=kb)

    elif data.startswith("mpla|"):
        _, pid, si = data.split("|")
        mp = multi_panel_by_pid(pid)
        svcs, err = multi_live_catalog(mp) if mp else (None, "Panel not found")
        try:
            sv = svcs[int(si)]
        except Exception:
            answer_callback(call["id"], "List changed - open Import again", show_alert=True)
            return
        n_add = 0
        for rg in sv["ranges"]:
            if multi_add_live_item(pid, sv.get("target") or sv["name"], rg["range"]) == "added":
                rg["exists"] = True
                n_add += 1
        if n_add:
            save_db()
        answer_callback(call["id"], f"✅ {n_add} new range(s) added to {sv.get('target') or sv['name']}", show_alert=True)
        txt, kb = _mp_live_ranges_view(mp, svcs, int(si), 0)
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup=kb)

    elif data.startswith("mplraw|"):
        pid = data.split("|", 1)[1]
        rs = _RAW_SAMPLES.get(pid, {})
        mp = multi_panel_by_pid(pid) or {}
        txt = (f"🔎 <b>Raw data from {html.escape(str(mp.get('name', '?')))}</b>\n\n<b>Live ranges:</b>\n<pre>{html.escape(rs.get('live', '(none yet - open Import first)'))}</pre>\n"
               f"<b>Live console:</b>\n<pre>{html.escape(rs.get('feed', '(no live console data)'))}</pre>\n"
               f"<i>API keys are never included. Send this to the developer to adapt the panel.</i>")
        send_message(chat_id, render_body_text(txt[:3900]))
        answer_callback(call["id"], "Sent below")

    elif data.startswith("mpltg|"):
        pid = data.split("|", 1)[1]
        mp = multi_panel_by_pid(pid)
        if not mp:
            answer_callback(call["id"], "❌ Panel not found!", show_alert=True)
            return
        mp["live_only"] = not mp.get("live_only", True)
        save_db()
        svcs, err = multi_live_catalog(mp, force=True)
        if err or not svcs:
            answer_callback(call["id"], "No active range found" if not err else str(err)[:150], show_alert=True)
            mp["live_only"] = False if mp["live_only"] else True
            _MP_LIVE.pop(pid, None)
            return
        txt, kb = _mp_live_services_view(mp, svcs)
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup=kb)
        answer_callback(call["id"], "Only active ranges" if mp["live_only"] else "Showing all ranges")

    elif data.startswith("mpln|"):
        _, pid, si = data.split("|")
        mp = multi_panel_by_pid(pid)
        svcs, err = multi_live_catalog(mp) if mp else (None, "Panel not found")
        try:
            sv = svcs[int(si)]
        except Exception:
            answer_callback(call["id"], "List changed - open Import again", show_alert=True)
            return
        user_states[chat_id] = "wait_mp_live_name"
        temp_data[chat_id] = {"msg_id": msg_id, "pid": pid, "si": int(si)}
        cur = sv.get("target") or sv["name"]
        edit_message(chat_id, msg_id, render_body_text(
            f"✏️ Send the <b>name</b> to save <b>{html.escape(sv['name'])}</b> ranges under.\n"
            f"Current: <b>{html.escape(cur)}</b>\n<i>Example: WhatsApp 2 (letters/numbers only). Send <code>-</code> to use the panel's own name.</i>"),
            reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"mpls|{pid}|{si}|0", "style": "danger"}]]})

    elif data.startswith("mplall|"):
        pid = data.split("|", 1)[1]
        mp = multi_panel_by_pid(pid)
        if not mp:
            answer_callback(call["id"], "❌ Panel not found!", show_alert=True)
            return
        edit_message(chat_id, msg_id, render_body_text("⏳ <i>Importing ALL live ranges from the panel...</i>"))
        added, skipped, err = multi_import_live(mp)
        _MP_LIVE.pop(pid, None)
        if err:
            res_text = f"❌ <b>Import failed</b>\n<code>{html.escape(str(err))}</code>"
        else:
            save_db()
            res_text = f"✅ <b>Imported {added} new range(s)</b>\nSkipped (country not detected): {skipped}"
        edit_message(chat_id, msg_id, render_body_text(res_text), reply_markup={"inline_keyboard": [[{"text": "🔧 Services", "callback_data": f"mps|{pid}", "style": "primary"}], [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{multi_panel_index(pid)}", "style": "primary"}]]})

    elif data in ["manage_api_panels", "manage_cpt_panels", "manage_voltx_panels", "manage_yehub_panels", "manage_multi_panels"]:
        if data == "manage_api_panels": p_type = "API Panel"
        elif data == "manage_voltx_panels": p_type = "VoltX Panel"
        elif data == "manage_yehub_panels": p_type = "YEHUB Panel"
        elif data == "manage_multi_panels": p_type = MULTI_TYPE
        else: p_type = "Auto Captcha Panel"
        p_list = [p for p in bot_settings["panels"] if p.get("type", "API Panel") == p_type]
        if p_type == "API Panel": icon = f"{PEM['world']} API"
        elif p_type == "VoltX Panel": icon = "🌐 VoltX"
        elif p_type == "YEHUB Panel": icon = "📡 YEHUB/YESMS"
        elif p_type == MULTI_TYPE: icon = "🧩 Multi"
        else: icon = f"{PEM['lock']} Auto Captcha"
        
        text = f"{icon} <b>{p_type}s Management</b>\n\n👀 <b>Active Monitors:</b> {len(p_list)}\n\n🟢 <b>Available Providers:</b>\n"
        for p in p_list:
            status = "Monitoring" if p['status'] == 'ON' else "Stopped"
            login_state = p.get('login_status', '')
            if p['type'] == 'Auto Captcha Panel':
                conf = f" {login_state}" if login_state else f"{PEM['ok']} Configured"
            elif p['type'] in ('VoltX Panel', 'YEHUB Panel', MULTI_TYPE):
                conf = f"{PEM['ok']} Configured" if p.get('api_key') else f"{PEM['no']} Not Configured"
            else:
                conf = f"{PEM['ok']} Configured" if p.get('api_url') else f"{PEM['no']} Not Configured"
            text += f"• {p['name']}: {PEM['ok'] if p['status']=='ON' else PEM['no']} {status} | {conf}\n"
        edit_message(chat_id, msg_id, render_body_text(text), reply_markup=typed_panels_list_keyboard(p_type))

    elif data in ["add_api_panel", "add_cpt_panel", "add_voltx_panel", "add_yehub_panel"]:
        user_states[chat_id] = "wait_for_panel_name"
        if data == "add_api_panel": p_type = "api"
        elif data == "add_voltx_panel": p_type = "voltx"
        elif data == "add_yehub_panel": p_type = "yehub"
        else: p_type = "logc"
        temp_data[chat_id] = {"msg_id": msg_id, "add_type": p_type}
        back_cb = "manage_api_panels" if p_type == "api" else ("manage_voltx_panels" if p_type == "voltx" else ("manage_yehub_panels" if p_type == "yehub" else "manage_cpt_panels"))
        edit_message(chat_id, msg_id, render_body_text("📝 Please send the name of the New Provider:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": back_cb, "style": "danger"}]]})

    elif data.startswith("add_ptype_"):
        pass

    elif data in ["list_del_api", "list_del_cpt", "list_del_voltx", "list_del_yehub", "list_del_multi"]:
        if data == "list_del_api": p_type = "API Panel"
        elif data == "list_del_voltx": p_type = "VoltX Panel"
        elif data == "list_del_yehub": p_type = "YEHUB Panel"
        elif data == "list_del_multi": p_type = MULTI_TYPE
        else: p_type = "Auto Captcha Panel"
        kb = []
        for idx, p in enumerate(bot_settings["panels"]):
            if p.get("type", "API Panel") == p_type:
                kb.append([{"text": f"Delete {p['name']}", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"do_del_pnl_{idx}", "style": "danger"}])
        if p_type == "API Panel": back_to = "manage_api_panels"
        elif p_type == "VoltX Panel": back_to = "manage_voltx_panels"
        elif p_type == "YEHUB Panel": back_to = "manage_yehub_panels"
        elif p_type == MULTI_TYPE: back_to = "manage_multi_panels"
        else: back_to = "manage_cpt_panels"
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": back_to, "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['trash']} <b>Select a Provider to Delete:</b>"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("do_del_pnl_"):
        idx = int(data.split("_")[3])
        if 0 <= idx < len(bot_settings["panels"]):
            p_type = bot_settings["panels"][idx].get("type", "API Panel")
            if p_type == MULTI_TYPE:
                multi_drop_store(multi_pid(bot_settings["panels"][idx]))
            del bot_settings["panels"][idx]
            save_db()
            answer_callback(call["id"], "✅ Provider Deleted!", show_alert=True)
            if p_type == "Auto Captcha Panel": back_mgr = "manage_cpt_panels"
            elif p_type == "VoltX Panel": back_mgr = "manage_voltx_panels"
            elif p_type == "YEHUB Panel": back_mgr = "manage_yehub_panels"
            elif p_type == MULTI_TYPE: back_mgr = "manage_multi_panels"
            else: back_mgr = "manage_api_panels"
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": back_mgr, "id": "internal"})

    elif data.startswith("tog_pnl_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["panels"]):
            p = bot_settings["panels"][idx]
            
            new_status = "ON" if p["status"] == "OFF" else "OFF"
            p["status"] = new_status
            if new_status == "ON":
                p["needs_warmup"] = True
            save_db()
            
            if p["type"] == "Auto Captcha Panel":
                text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>Login Status:</b> {p.get('login_status', 'Unknown')}\n<b>Login URL:</b> <code>{p.get('login_url', 'None')}</code>\n<b>User:</b> <code>{p.get('username', 'None')}</code>"
            elif p["type"] == MULTI_TYPE:
                text = multi_panel_text(p)
            elif p["type"] == "VoltX Panel":
                text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>Base URL:</b> <code>{p.get('base_url', 'None')}</code>\n<b>API Key:</b> <code>{p.get('api_key', 'None')}</code>"
            else:
                text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Token:</b> <code>{p.get('token', 'None')}</code>"
            edit_message(chat_id, msg_id, render_body_text(text), reply_markup=panel_config_keyboard(idx))

    elif data.startswith("conf_pnl_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["panels"]):
            p = bot_settings["panels"][idx]
            if p["type"] == "Auto Captcha Panel":
                text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>Login Status:</b> {p.get('login_status', 'Unknown')}\n<b>Login URL:</b> <code>{p.get('login_url', 'None')}</code>\n<b>User:</b> <code>{p.get('username', 'None')}</code>\n<b>Num Col:</b> {p.get('num_col_name')} (Idx: {p.get('num_col_idx')})\n<b>Msg Col:</b> {p.get('msg_col_name')} (Idx: {p.get('msg_col_idx')})"
            elif p["type"] == MULTI_TYPE:
                text = multi_panel_text(p)
            elif p["type"] == "VoltX Panel":
                api_key_masked = (p.get('api_key', '')[:4] + "****" + p.get('api_key', '')[-4:]) if len(p.get('api_key', '')) > 8 else p.get('api_key', 'None')
                text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>Base URL:</b> <code>{p.get('base_url', 'None')}</code>\n<b>API Key:</b> <code>{api_key_masked}</code>\n<b>GetNum URL:</b> <code>{p.get('getnum_url', 'Auto')}</code>\n<b>GetMsg URL:</b> <code>{p.get('getmsg_url', 'Auto')}</code>\n<b>Traffic URL:</b> <code>{p.get('traffic_url', 'Auto')}</code>"
            elif p["type"] == "YEHUB Panel":
                # 🌟 YEHUB/YESMS — কখনো পুরো API Key দেখানো হয় না (মাঝেরটুকু ****)
                api_key_masked = mask_secret(p.get("api_key", ""))
                rec_txt = "All (Unlimited)" if p.get("records", 0) == 0 else str(p.get("records"))
                srv_count = sum(len(cnts) for cnts in bot_settings.get("yehub_services", {}).values())
                text = (f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n"
                        f"<b>API Key:</b> <code>{api_key_masked}</code>\n<b>Get Number URL:</b> <code>{p.get('getnum_url', 'None')}</code>\n"
                        f"<b>Get OTP URL:</b> <code>{p.get('otp_url') or 'Not set'}</code>\n<b>Allocate URL:</b> <code>{p.get('allocate_url', 'None')}</code>\n"
                        f"<b>Records:</b> {rec_txt}\n<b>Configured Services/Countries:</b> {srv_count}")
            else:
                text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Token:</b> <code>{p.get('token', 'None')}</code>\n<b>Full API URL:</b> <code>{p.get('full_api_url', 'None')}</code>"
            edit_message(chat_id, msg_id, render_body_text(text), reply_markup=panel_config_keyboard(idx))

    elif data.startswith("set_p_api_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_p_api"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the API URL for this provider:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_tok_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_p_tok"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the Token for this provider:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_fapi_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_p_fapi"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the FULL API URL (Example: http://api.com/get?key=YOUR_TOKEN&start=0):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_rec_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_p_rec"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the number of records to fetch (e.g. 10).\nType <code>0</code> for Unlimited:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})


    # ==========================================
    # 🌟 VoltX Panel Edit Callbacks
    # ==========================================
    elif data.startswith("set_p_vbase_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_voltx_base_url"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("🌐 <b>VoltX Base URL</b>\n\nSend the Base API URL:\n<i>Example: https://api.2oo9.cloud/XXX/tnevs/@public/api</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_vkey_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_voltx_api_key"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("🔑 <b>VoltX API Key</b>\n\nSend your API Key / Token:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_vgetnum_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_voltx_getnum_url"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📥 <b>VoltX GetNum URL</b>\n\nSend GetNum URL (or leave blank to use auto):\n<i>Default: {base_url}/getnum</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_vgetmsg_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_voltx_getmsg_url"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📨 <b>VoltX GetMsg URL</b>\n\nSend GetMsg URL (or leave blank to use auto):\n<i>Default: {base_url}/success-otp</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_vtraf_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_voltx_traffic_url"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📊 <b>VoltX Traffic URL</b>\n\nSend Traffic URL (or leave blank to use auto):\n<i>Default: {base_url}/console</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    # ==========================================
    # 🌟 YEHUB/YESMS Panel Edit Callbacks
    # ==========================================
    elif data.startswith("set_p_ykey_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_yehub_api_key"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("🔑 <b>YEHUB API Key</b>\n\nSend your API Key (sent via <code>authkey</code> header, never in the URL):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_ygetnum_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_yehub_getnum_url"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📞 <b>YEHUB Get Number URL</b>\n\nSend the URL:\n<i>Default: https://yesms.online/api/user_numbers</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_yotp_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_yehub_otp_url"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📩 <b>YEHUB Get OTP URL</b>\n\nSend the OTP-polling endpoint URL (check YEHUB's API docs for the exact path):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_yalloc_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_yehub_allocate_url"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("➕ <b>YEHUB Allocate Number URL</b>\n\nSend the URL:\n<i>Default: https://yesms.online/api/allocate_number</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_yrec_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_yehub_records"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📊 Send the number of records to fetch (e.g. 10).\nType <code>0</code> for Unlimited:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("test_p_conn_"):
        idx = int(data.split("_")[3])
        p = bot_settings["panels"][idx]
        wait_msg = send_message(chat_id, render_body_text("⏳ Testing connection. Please wait..."))
        wait_msg_id = wait_msg.get("result", {}).get("message_id") if wait_msg else None
        answer_callback(call["id"])
        
        try:
            parsed = []
            raw_text = ""
            
            if p["type"] == "VoltX Panel":
                base_url = p.get("base_url", "").strip()
                api_key = p.get("api_key", "").strip()
                if not base_url or not api_key:
                    if wait_msg_id: delete_message(chat_id, wait_msg_id)
                    send_message(chat_id, render_body_text("❌ Please set Base URL and API Key first!"))
                    return
                getmsg_url = p.get("getmsg_url", "").strip() or f"{base_url.rstrip('/')}/success-otp"
                headers_vx = {"Content-Type": "application/json", "mauthapi": api_key}
                try:
                    res_vx = requests.get(getmsg_url, headers=headers_vx, timeout=15)
                    if wait_msg_id: delete_message(chat_id, wait_msg_id)
                    if res_vx.status_code == 200:
                        d = res_vx.json()
                        otps = d.get("data", {}).get("otps", [])
                        if isinstance(otps, list) and otps:
                            sample = otps[0]
                            txt = f"✅ <b>VoltX Connection OK!</b>\n\n🔢 OTPs in queue: <b>{len(otps)}</b>\n\n<b>Sample Entry:</b>\n📱 Number: <code>{sample.get('number','?')}</code>\n📝 Message: <code>{html.escape(str(sample.get('message',''))[:200])}</code>\n🔐 OTP: <code>{extract_otp_code(str(sample.get('message','')))}</code>"
                            send_message(chat_id, render_body_text(txt))
                        else:
                            send_message(chat_id, render_body_text(f"✅ <b>VoltX Connected!</b> No OTPs in queue yet.\n\n<code>{html.escape(str(res_vx.text)[:300])}</code>"))
                    else:
                        send_message(chat_id, render_body_text(f"❌ <b>VoltX Connection Failed!</b>\nHTTP {res_vx.status_code}\n<code>{html.escape(str(res_vx.text)[:300])}</code>"))
                except Exception as e:
                    if wait_msg_id: delete_message(chat_id, wait_msg_id)
                    send_message(chat_id, render_body_text(f"❌ <b>VoltX Error:</b> {html.escape(str(e))}"))
                return

            elif p["type"] == MULTI_TYPE:
                if wait_msg_id: delete_message(chat_id, wait_msg_id)
                ok_t, info_t = multi_test(p)
                send_message(chat_id, render_body_text(("✅ <b>Multi Panel</b>\n\n" if ok_t else "❌ <b>Multi Panel</b>\n\n") + html.escape(info_t)))
                return

            elif p["type"] == "YEHUB Panel":
                if wait_msg_id: delete_message(chat_id, wait_msg_id)
                api_key = p.get("api_key", "").strip()
                getnum_url = p.get("getnum_url", "").strip()
                if not api_key or not getnum_url:
                    send_message(chat_id, render_body_text("❌ Please set API Key and Get Number URL first!"))
                    return
                ok, msg = test_yehub_connection(getnum_url, api_key)
                send_message(chat_id, render_body_text(msg))
                return

            elif p["type"] == "Auto Captcha Panel":
                sess = panel_sessions.get(idx)
                login_url = p.get("login_url", "").strip()
                if not login_url.startswith("http"): login_url = "http://" + login_url
                msg_link = p.get("msg_link", "").strip()
                if not msg_link.startswith("http") and msg_link != "": msg_link = "http://" + msg_link
                check_url = msg_link if msg_link else f"{login_url.split('/login')[0]}/client/SMSCDRStats"

                # Try up to 2 times: once with existing session, once after fresh login
                for attempt in range(2):
                    if not sess:
                        success = attempt_auto_login(p, idx)
                        save_db()
                        if not success:
                            if wait_msg_id: delete_message(chat_id, wait_msg_id)
                            send_message(chat_id, render_body_text(f"❌ <b>Auto Login Failed!</b>\nReason: {html.escape(str(p.get('login_status', 'Unknown')))}"))
                            return
                        sess = panel_sessions.get(idx)
                    try:
                        # 🌟 test connection supports sAjaxSource & HTML table parser
                        parsed, raw_text = fetch_cpt_panel_cdrs(p, sess, check_url)
                        break  # success — exit retry loop
                    except Exception as sess_err:
                        if "Session expired" in str(sess_err) and attempt == 0:
                            # Session expired — clear and re-login on next attempt
                            if idx in panel_sessions: del panel_sessions[idx]
                            sess = None
                            continue
                        raise  # re-raise on second attempt or other errors

            else:
                full_url = p.get("full_api_url", "").strip()
                url = p.get("api_url", "").strip()
                token = p.get("token", "").strip()
                if not full_url and not url:
                    if wait_msg_id: delete_message(chat_id, wait_msg_id)
                    send_message(chat_id, render_body_text("❌ Please Set API URL or Full API URL first!"))
                    return
                
                urls_to_try = []
                if full_url:
                    urls_to_try.append(full_url)
                else:
                    if "{token}" in url or "{key}" in url:
                        urls_to_try.append(url.replace("{token}", token).replace("{key}", token))
                    elif "token=" in url or "key=" in url:
                        urls_to_try.append(url)
                    else:
                        sep = '&' if '?' in url else '?'
                        urls_to_try.append(f"{url}{sep}token={token}")
                        urls_to_try.append(f"{url}{sep}key={token}&start=0")
                        urls_to_try.append(f"{url}{sep}key={token}")
                    
                parsed = []
                raw_text = ""
                headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}
                # 🌟 Zenex Network requires the API key via a "mapikey" header, not a URL param
                zenex_target = full_url or url
                if "zenexnetwork.com" in zenex_target:
                    zenex_key = token
                    if not zenex_key:
                        try:
                            zenex_key = parse_qs(urlparse(zenex_target).query).get('key', [''])[0]
                        except Exception:
                            zenex_key = ""
                    if zenex_key:
                        headers['mapikey'] = zenex_key
                for try_url in urls_to_try:
                    try:
                        res = requests.get(try_url, headers=headers, timeout=10)
                        raw_text = res.text
                        parsed = parse_panel_response(raw_text, p)
                        if parsed:
                            if not full_url and try_url != url and token:
                                p["api_url"] = try_url.replace(token, "{token}")
                                save_db()
                            break
                    except: pass
                 
            if wait_msg_id: delete_message(chat_id, wait_msg_id)
                 
            if parsed:
                txt = f"✅ <b>Connection Successful!</b>\n\n🎯 <b>Parsed Data Sample (Max 3):</b>\n\n"
                
                for i, sample in enumerate(parsed[:3]):
                    num = sample['number']
                    msg = sample['message']
                    otp = sample['otp']
                    
                    detected_app = detect_service(msg)
                    app_name = detected_app if detected_app else p.get("name", "Unknown")
                    app_full_name, prem_app_html = get_service_info_html(app_name, msg)
                    
                    txt += f"<b>{i+1}.</b> {prem_app_html} <b>{app_full_name}</b>\n"
                    txt += f"📱 Number: <code>{num}</code>\n"
                    txt += f"📝 Full Msg: <code>{html.escape(msg)}</code>\n"
                    txt += f"🔐 OTP: <code>{otp}</code>\n"
                    txt += "➖" * 12 + "\n"
                    
                send_message(chat_id, render_body_text(txt))
            else:
                if p["type"] == "Auto Captcha Panel":
                    try:
                        soup = BeautifulSoup(raw_text, 'html.parser')
                        tables = soup.find_all('table')
                        if tables:
                            full_table_data = "🔍 FULL TABLE DATA (A-Z)\n" + "="*50 + "\n\n"
                            for t_idx, table in enumerate(tables):
                                full_table_data += f"--- Table {t_idx+1} ---\n"
                                rows = table.find_all('tr')
                                for r_idx, row in enumerate(rows):
                                    cols = row.find_all(['th', 'td'])
                                    col_texts = [f"[{c_idx+1}] {c.get_text(separator=' ', strip=True)}" for c_idx, c in enumerate(cols)]
                                    full_table_data += f"Row {r_idx+1}: {' | '.join(col_texts)}\n"
                                full_table_data += "\n" + "="*50 + "\n"
                            
                            send_document(chat_id, f"Full_Panel_Data_{idx}.txt", full_table_data.encode('utf-8'))
                            fail_txt = f"⚠️ <b>Connected, but couldn't parse OTP data!</b>\n\n<i>I have sent the complete (A-Z) data of that link in a Text File. Open the file and check the correct Column Number (e.g.: [1], [3]) then update in panel.</i>"
                            send_message(chat_id, render_body_text(fail_txt))
                        else:
                            send_message(chat_id, render_body_text(f"⚠️ <b>Connected, but no HTML Table found!</b>\nMake sure the message link is correct."))
                    except Exception as e:
                        send_message(chat_id, render_body_text(f"❌ <b>Error parsing HTML:</b> {html.escape(str(e))}"))
                else:
                    safe_html = html.escape(str(raw_text)[:300])
                    send_message(chat_id, render_body_text(f"⚠️ <b>Connected, but couldn't find/parse OTP data.</b>\n\n<i>Make sure your API config is correct.</i>\n\nRaw HTML/Data (excerpt):\n<code>{safe_html}...</code>"))
        except Exception as e:
            if wait_msg_id: delete_message(chat_id, wait_msg_id)
            send_message(chat_id, render_body_text(f"❌ <b>Connection Failed!</b>\nError: {html.escape(str(e))}"))

    elif data == "abhi_control":
        if chat_id in user_states: del user_states[chat_id]
        edit_message(chat_id, msg_id, render_body_text("🕹 <b>ARIYAN CONTROL PANEL</b>"), reply_markup=abhi_control_keyboard())

    elif data in ("abhi_latency", "latency_refresh"):
        if not is_admin(chat_id):
            answer_callback(call["id"], "Admins only", show_alert=True)
            return
        lat_probe()
        kb_lat = [[{"text": "🔄 Refresh", "callback_data": "latency_refresh", "style": "success"}]]
        if data == "abhi_latency":
            kb_lat.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_abhi_edit", "style": "primary"}])
        try:
            edit_message(chat_id, msg_id, render_body_text(lat_text()), reply_markup={"inline_keyboard": kb_lat})
        except Exception:
            pass
        answer_callback(call["id"], "Updated")

    elif data == "abhi_toggle_tstyle":
        bot_settings["traffic_style2"] = not bot_settings.get("traffic_style2", False)
        save_db()
        edit_message(chat_id, msg_id, render_body_text("🕹 <b>ARIYAN CONTROL PANEL</b>\n\n📊 Live Traffic style: <b>" + ("STYLE 2 (service | country | %)" if bot_settings["traffic_style2"] else "DEFAULT") + "</b>"), reply_markup=abhi_control_keyboard())

    elif data == "abhi_toggle_recycle":
        bot_settings["recycle_numbers"] = not bot_settings.get("recycle_numbers", False)
        save_db()
        edit_message(chat_id, msg_id, render_body_text("🕹 <b>ARIYAN CONTROL PANEL</b>\n\n♻️ Recycle used numbers: <b>" + ("ON - when numbers run out, used numbers are given out again" if bot_settings["recycle_numbers"] else "OFF - when numbers run out, users see out of stock") + "</b>"), reply_markup=abhi_control_keyboard())

    elif data == "abhi_toggle_w":
        bot_settings["withdraw_on"] = not bot_settings["withdraw_on"]
        save_db()
        edit_message(chat_id, msg_id, render_body_text("🕹 <b>ARIYAN CONTROL PANEL</b>"), reply_markup=abhi_control_keyboard())

    elif data == "manage_w_methods":
        edit_message(chat_id, msg_id, render_body_text("💳 <b>WITHDRAWAL METHODS</b>\n\nManage your withdrawal methods below:"), reply_markup=w_methods_keyboard())

    elif data == "add_wm":
        user_states[chat_id] = "wait_for_add_wm"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the name of the new Withdrawal Method:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_w_methods", "style": "danger"}]]})

    elif data.startswith("del_wm_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["w_methods"]):
            del bot_settings["w_methods"][idx]
            save_db()
            answer_callback(call["id"], "✅ Method deleted!", show_alert=True)
            edit_message(chat_id, msg_id, render_body_text("💳 <b>WITHDRAWAL METHODS</b>\n\nManage your withdrawal methods below:"), reply_markup=w_methods_keyboard())

    elif data.startswith("abhi_"):
        key = data.replace("abhi_", "")
        key_map = {"min_w": "min_withdraw", "otp_r": "otp_reward", "ref_r": "refer_reward", "cool": "cooldown", "num_req": "num_req", "num_share": "num_share", "owner_ttl": "number_owner_ttl", "traffic_min": "traffic_minutes", "traffic_rows": "traffic_rows", "sup_link": "support_link", "w_group": "w_group"}
        if key in key_map:
            temp_data[chat_id] = {"msg_id": msg_id, "key": key_map[key]}
            user_states[chat_id] = "set_abhi"
            cancel_kb = {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_abhi_edit", "style": "danger"}]]}
            edit_message(chat_id, msg_id, render_body_text(f"📝 Please send the new value for <code>{key_map[key]}</code>:"), reply_markup=cancel_kb)
            answer_callback(call["id"])

    elif data.startswith("g_s_"):
        service = data.split("g_s_")[1]
        stock_groups = get_stock_groups(only_service=service)  # 🌟 একই ফাংশন যেটা Unused Stock-ও ব্যবহার করে
        country_display = {}  # normalized_key -> প্রথম দেখা আসল নাম (দেখানোর জন্য)
        for (s_n, c_n), gdata in stock_groups.items():
            if gdata["nums"]:          # 🧹 a country whose uploaded numbers are all used up is no longer offered
                country_display[c_n] = gdata["display_country"]
        nexa_cnts = set(bot_settings.get("nexa_services", {}).get(service, {}).keys())
        voltx_cnts = set(bot_settings.get("voltx_services", {}).get(service, {}).keys())
        yehub_cnts = set(bot_settings.get("yehub_services", {}).get(service, {}).keys())
        for c in nexa_cnts.union(voltx_cnts).union(yehub_cnts).union(multi_country_names(service)):
            nk = _norm_key(c)
            if nk not in country_display:
                country_display[nk] = c.strip()
        _ranked_c = at_rank_countries(service, list(country_display.values()))
        all_countries = [c_ for c_, _h in _ranked_c]
        _c_hits = {c_: _h for c_, _h in _ranked_c}
        
        c_msg = bot_settings["custom_messages"].get("select_country", {})
        raw_txt = c_msg.get("text", "📌 Select a country for {service}:").replace("{service}", service)
        txt = render_body_text(raw_txt)
        
        flags_db = bot_settings.get("premium_flags", {})
        kb = []
        for c in all_countries:
            c_n = _norm_key(c)
            emoji_id = "5780471598922337683" # Default flag (icon field — bonus visual, may not always render)
            for flag_code, flag_data in flags_db.items():
                iso = flag_data.get("iso", "").upper()
                name = flag_data.get("name", "").upper()
                if c.upper() == iso or c.upper() == name or c.upper() in name or name in c.upper():
                    if str(flag_data.get("id", "")).isdigit():
                        emoji_id = flag_data["id"]
                        break

            # 🌟 get_stock_groups() থেকেই সংখ্যা আসে — Unused Stock-এর সাথে সবসময় মিলবে
            group = stock_groups.get((_norm_key(service), c_n))
            stock_count = len(group["nums"]) if group else 0
            # 🎯 এই Service + Country এর জন্য নির্দিষ্ট (অথবা default) OTP reward দেখানো — screenshot এর মতো
            reward_val = get_otp_reward(service, country_name=c)
            # 🌟 flag টা button icon এর বদলে সরাসরি টেক্সটে বসানো হচ্ছে (broadcast এ যেভাবে reliable-ভাবে দেখায় ঠিক সেভাবে) — icon_custom_emoji_id field সবসময় সব platform এ ভরসাযোগ্যভাবে রেন্ডার হয় না
            flag_char = _flag_from_country_name(c)
            btn_text = f"{flag_char} {c} ({reward_val} {get_currency()})" + at_tag(_c_hits.get(c, 0))

            kb.append([{"text": btn_text, "icon_custom_emoji_id": emoji_id, "callback_data": f"g_c_{service}_{c}", "style": "primary"}])
        
        for b in c_msg.get("buttons", []): 
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
            
        kb.append([{"text": "🔙 Back To Services", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_services", "style": "primary"}])
        edit_message(chat_id, msg_id, txt, reply_markup={"inline_keyboard": kb})
        at_live_register(chat_id, msg_id, "cty", service, txt, {"inline_keyboard": kb})

    elif data == "back_to_services":
        local_srvs = local_services_with_stock()
        nexa_srvs = set(bot_settings.get("nexa_services", {}).keys())
        voltx_srvs = set(bot_settings.get("voltx_services", {}).keys())
        yehub_srvs = set(bot_settings.get("yehub_services", {}).keys())
        all_services = local_srvs.union(nexa_srvs).union(voltx_srvs).union(yehub_srvs).union(multi_service_names())
        if not all_services:
            try:
                at_auto_import(force=True)
            except Exception as _ie:
                print(f"⚠️ auto import: {_ie}")
            all_services = local_services_with_stock().union(nexa_srvs).union(voltx_srvs).union(yehub_srvs).union(multi_service_names())

        if not all_services:
            edit_message(chat_id, msg_id, render_body_text(f"{PEM['no']} No numbers or services available!"), reply_markup={"inline_keyboard": [[{"text": "❌ Close", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "close_msg", "style": "danger"}]]})
        else:
            c_msg = bot_settings["custom_messages"].get("get_number", {})
            txt = render_body_text(c_msg.get("text", f"{PEM['pin']} Select Service"))

            apps_db = bot_settings.get("premium_apps", {})
            kb = []
            for s, _hits in at_rank_services(all_services):
                emoji_id = "5352694861990501856"  # Default icon
                for app_key, app_data in apps_db.items():
                    if s.upper() == app_key or s.upper() in app_key or app_key in s.upper():
                        if str(app_data.get("id", "")).isdigit():
                            emoji_id = app_data["id"]
                            break
                kb.append([{"text": f"{s}{at_tag(_hits)}", "icon_custom_emoji_id": emoji_id, "callback_data": f"g_s_{s}", "style": "primary"}])

            for b in c_msg.get("buttons", []):
                b_copy = b.copy()
                if "style" not in b_copy: b_copy["style"] = "primary"
                kb.append([b_copy])

            edit_message(chat_id, msg_id, txt, reply_markup={"inline_keyboard": kb})
            at_live_register(chat_id, msg_id, "svc", None, txt, {"inline_keyboard": kb})

    elif data.startswith("g_c_") or data.startswith("c_n_"):
        # 1. Global cooldown check (for all number methods)
        now = time.time()
        if now - user_cooldowns.get(chat_id, 0) < bot_settings["cooldown"]:
            answer_callback(call["id"], f"⌛ Please wait {int(bot_settings['cooldown'] - (now - user_cooldowns.get(chat_id, 0)))}s.", show_alert=True)
            return
        
        # Cooldown update
        user_cooldowns[chat_id] = now
        _cc_removed = _cc_removed_in_message(call)       # 'Remove CC' stays ON after Change Number
        
        # (আগেরটা expire করা হয় না — একাধিক number একসাথে সক্রিয় থাকতে পারবে)

        # If coming from search number
        if data.startswith("c_n_s_"):
            parts_s = data.split("_")
            query = parts_s[3]
            service_from_cb = parts_s[4] if len(parts_s) > 4 else None
            strict_rg = len(parts_s) > 5 and parts_s[5] == "x"   # 📡 ইউজার নির্দিষ্ট range বেছেছে → শুধু সেই range থেকেই
            
            allowed_countries = bot_settings.get("search_countries", [])
            if allowed_countries and not any(query.startswith(c) for c in allowed_countries):
                answer_callback(call["id"], "❌ This country code is not allowed for search!", show_alert=True)
                return
                
            edit_message(chat_id, msg_id, render_body_text("⌛ <i>Processing... Finding Number...</i>"))
            wait_msg_id = msg_id
            
            found_indices = []
            for b_id, b_data in number_batches.items():
                for idx, n_obj in enumerate(b_data["numbers"]):
                    if n_obj["num"].replace("+", "").startswith(query) and chat_id not in n_obj.get("used_by", []) and n_obj.get("shares", 0) < bot_settings.get("num_share", 1):
                        found_indices.append((b_id, idx))

            # Recycle: if no available numbers, reset all matching numbers
            if not found_indices and bot_settings.get("recycle_numbers", False):
                has_matching = False
                for b_id, b_data in number_batches.items():
                    for n_obj in b_data["numbers"]:
                        if n_obj["num"].replace("+", "").startswith(query):
                            has_matching = True
                            n_obj["shares"] = 0
                            n_obj["used_by"] = []
                if has_matching:
                    for b_id, b_data in number_batches.items():
                        for idx, n_obj in enumerate(b_data["numbers"]):
                            if n_obj["num"].replace("+", "").startswith(query):
                                found_indices.append((b_id, idx))

            fetched_nums = []
            if not found_indices:
                nexa_found = False
                nexa_keys = bot_settings.get("nexa_keys", [])
                search_range = query + ("X" * (11 - len(query))) if len(query) < 11 else query
                
                # 🔁 একই Service+Country-র অন্য range গুলোও fallback হিসেবে ধরা হয়
                alt_ranges = []
                if service_from_cb and not strict_rg:
                    _cnt_nx = _nexa_country_for_range(service_from_cb, query)
                    alt_ranges = [r for r in bot_settings.get("nexa_services", {}).get(service_from_cb, {}).get(_cnt_nx, []) if r != query]
                    random.shuffle(alt_ranges)
                nx_cands = [search_range] + [(r + ("X" * (11 - len(r))) if len(r) < 11 else r) for r in alt_ranges]
                nx_dead = set()
                for _i in range(get_num_req("nexa")):
                    got_one = False
                    live = [rg for rg in nx_cands if rg not in nx_dead]
                    if not live: break
                    live = live[_i % len(live):] + live[:_i % len(live)]  # round-robin
                    for rg in live:
                        for api_key in nexa_keys:
                            try:
                                headers = {"X-API-Key": api_key}
                                res = requests.post(f"{NEXA_BASE_URL}/api/v1/numbers/get", json={"range": rg, "format": "normal"}, headers=headers, timeout=10)
                                data = res.json()
                                if data.get("success") and data.get("number"):
                                    num_str = str(data["number"]).replace("+", "")
                                    number_id = data.get("number_id")
                                    fetched_nums.append(num_str)
                                    nexa_assigned_numbers[num_str] = chat_id
                                    if service_from_cb:
                                        record_number_source(num_str, service_from_cb, _nexa_country_for_range(service_from_cb, query))
                                    nexa_found = True
                                    got_one = True
                                    total_assigned_stats += 1
                                    if number_id:
                                        threading.Thread(target=poll_otp_with_status, args=(number_id, num_str, chat_id, api_key), daemon=True).start()
                                    break
                            except: continue
                        if got_one: break
                        nx_dead.add(rg)
                    if not got_one: break
                        
                if not nexa_found:
                    answer_callback(call["id"], "❌ Number out of stock!", show_alert=True)
                    delete_message(chat_id, wait_msg_id)
                    return
                save_db()
            else:
                random.shuffle(found_indices)
                for b_id, idx in found_indices:
                    if len(fetched_nums) >= bot_settings.get("num_req", 1): break
                    n_obj = number_batches[b_id]["numbers"][idx]
                    num_str = n_obj["num"]
                    record_number_source(num_str, number_batches[b_id]["service"], number_batches[b_id]["country"])
                    fetched_nums.append(num_str)
                    n_obj["shares"] += 1
                    n_obj["used_by"].append(chat_id)
                    total_assigned_stats += 1
                    if n_obj["shares"] >= bot_settings.get("num_share", 1):
                        if num_str not in used_numbers_list:
                            used_numbers_list.append(num_str)
                save_db()
                
            kb = []
            if service_from_cb:
                app_full_name, _ = get_service_info_html(service_from_cb)
                emoji_id_srv = "5337302974806922068"
                for app_key, app_data in bot_settings.get("premium_apps", {}).items():
                    if service_from_cb.upper() == app_key or service_from_cb.upper() in app_key or app_key in service_from_cb.upper():
                        if str(app_data.get("id", "")).isdigit(): emoji_id_srv = app_data["id"]; break
                kb.append([{"text": f"{app_full_name}", "icon_custom_emoji_id": emoji_id_srv, "callback_data": "ignore", "style": "primary"}])

            flags_db = bot_settings.get("premium_flags", {})
            for num in fetched_nums:
                _, iso = get_flag_and_code(num)
                display_num = f"+{num}" if not str(num).startswith("+") else str(num)
                emoji_id = "5780471598922337683"
                flag_char = "🌍"
                for flag_code, flag_data in flags_db.items():
                    if iso == flag_data.get("iso"):
                        if str(flag_data.get("id", "")).isdigit(): emoji_id = flag_data["id"]
                        flag_char = flag_data.get("char", "🌍")
                        break
                kb.append([{"text": f"{flag_char} {display_num}", "icon_custom_emoji_id": emoji_id, "copy_text": {"text": display_num}, "style": "primary"}])
            kb.append([{"text": "🔄 Change Number", "icon_custom_emoji_id": "5420155432272438703", "callback_data": (f"c_n_s_{query}_{service_from_cb}" + ("_x" if strict_rg else "") if service_from_cb else f"c_n_s_{query}"), "style": "primary"},
                       {"text": "📢 OTP Group", "icon_custom_emoji_id": "5190447043545438788", "url": bot_settings["otp_link"], "style": "primary"}])
            
            c_btns = bot_settings["custom_messages"].get("search_number", {}).get("buttons", [])
            for c_b in c_btns: 
                b_copy = c_b.copy()
                if "style" not in b_copy: b_copy["style"] = "primary"
                kb.append([b_copy])
            
            edit_message(chat_id, wait_msg_id, render_body_text("╔═══════════════╗\n║ 💬 Waiting For SMS...\n╚═══════════════╝"), reply_markup={"inline_keyboard": kb})
            add_active_session(chat_id, wait_msg_id, fetched_nums)
            return

        # If coming from upload or service
        parts = data.split("_")
        service = parts[2]
        country = parts[3]
        forced_idx = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else None   # 📡 ইউজারের বেছে নেওয়া range-এর নম্বর

        available_indices = []
        # Check Local Stock First
        for b_id, b_data in number_batches.items():
            if b_data["service"] == service and b_data["country"] == country:
                for idx, n_obj in enumerate(b_data["numbers"]):
                    # 🌟 num_share সীমা পার হয়ে যাওয়া নাম্বার (already "used up") আর কাউকে দেওয়া হবে না
                    if chat_id not in n_obj.get("used_by", []) and n_obj.get("shares", 0) < bot_settings.get("num_share", 1):
                        available_indices.append((b_id, idx))

        # Recycle: if no available numbers, reset all matching numbers
        if not available_indices and bot_settings.get("recycle_numbers", False):
            has_matching = False
            for b_id, b_data in number_batches.items():
                if b_data["service"] == service and b_data["country"] == country:
                    for n_obj in b_data["numbers"]:
                        has_matching = True
                        n_obj["shares"] = 0
                        n_obj["used_by"] = []
            if has_matching:
                for b_id, b_data in number_batches.items():
                    if b_data["service"] == service and b_data["country"] == country:
                        for idx, n_obj in enumerate(b_data["numbers"]):
                            available_indices.append((b_id, idx))

        # IF NO LOCAL STOCK, Check Nexa Services
        if not available_indices:
            # 📡 একই Service+Country-তে একাধিক Range থাকলে ইউজারকে আলাদা আলাদা বাটনে দেখানো হয়;
            # যেটা বাছবে শুধু সেই range থেকেই নাম্বার দেওয়া হয় (অন্য range-এ fallback হয় না)।
            _opts = range_options(service, country)
            forced_opt = _opts[forced_idx] if (forced_idx is not None and forced_idx < len(_opts)) else None
            if forced_opt is None and len(_opts) > 1:
                _kb = [[{"text": f"📡 {range_label(o)}", "callback_data": f"g_c_{service}_{country}_{i}", "style": "primary"}] for i, o in enumerate(_opts[:60])]
                _kb.append([{"text": "⬅️ Back", "icon_custom_emoji_id": "5780471598922337683", "callback_data": f"g_s_{service}", "style": "success"}])
                user_cooldowns[chat_id] = 0   # picker দেখানো আসল request নয় — cooldown যেন পরের ক্লিক আটকে না দেয়
                answer_callback(call["id"])
                edit_message(chat_id, msg_id, render_body_text(f"📡 <b>{html.escape(service)} — {html.escape(country)}</b>\n\n👇 Select a range:"), reply_markup={"inline_keyboard": _kb})
                return
            ridx_kb = forced_idx if forced_opt else None
            nexa_srv_data = bot_settings.get("nexa_services", {}).get(service, {}).get(country)
            if forced_opt:
                nexa_srv_data = [forced_opt["range"]] if forced_opt["src"] == "nexa" else None
            if nexa_srv_data and len(nexa_srv_data) > 0:
                random_range = random.choice(nexa_srv_data)
                # Redirect to Nexa Search Flow (Reset cooldown to prevent block)
                user_cooldowns[chat_id] = 0
                handle_callback({"message": call["message"], "data": f"c_n_s_{random_range}_{service}" + ("_x" if forced_opt else ""), "id": call["id"]})
                return

            # 🌟 Check VoltX Services as fallback
            number_obtained = False
            voltx_srv_data = bot_settings.get("voltx_services", {}).get(service, {}).get(country)
            if forced_opt:
                voltx_srv_data = [forced_opt["range"]] if forced_opt["src"] == "voltx" else None
            if voltx_srv_data and len(voltx_srv_data) > 0:
                random_prefix = random.choice(voltx_srv_data)
                # Find an ON VoltX Panel
                vx_panel = next((p for p in bot_settings["panels"] if p.get("type") == "VoltX Panel" and p.get("status") == "ON" and p.get("base_url") and p.get("api_key")), None)
                if not vx_panel:
                    answer_callback(call["id"], "❌ No active VoltX Panel found! Please configure & turn ON a VoltX Panel from Admin Panel.", show_alert=True)
                else:
                    edit_message(chat_id, msg_id, render_body_text("⌛ <i>Processing... Getting Number...</i>"))
                    try:
                        base_url = vx_panel.get("base_url", "").rstrip("/")
                        api_key = vx_panel.get("api_key", "")
                        getnum_url = vx_panel.get("getnum_url", "").strip() or f"{base_url}/getnum"
                        headers_vx = {"Content-Type": "application/json", "mauthapi": api_key}
                        # 🌟 একবারে get_num_req("voltx") টা নাম্বার (Local batch-এর num_req-এর মতো)
                        want_vx = get_num_req("voltx")
                        got_vx = []
                        vx_ranges = list(voltx_srv_data); random.shuffle(vx_ranges)
                        vx_dead, _rr = set(), 0
                        # 🔁 একাধিক range থাকলে ঘুরিয়ে-ফিরিয়ে নেয়; কোনো range ব্যর্থ হলে সেটা বাদ দিয়ে পরেরটা চেষ্টা করে
                        for _try in range(want_vx * 2 + len(vx_ranges)):
                            if len(got_vx) >= want_vx: break
                            live = [r for r in vx_ranges if r not in vx_dead]
                            if not live: break
                            rg = live[_rr % len(live)]; _rr += 1
                            n_str, v_err = voltx_allocate_number(getnum_url, headers_vx, rg)
                            if not n_str:
                                print(f"⚠️ VoltX [{rg}]: {v_err}")
                                vx_dead.add(rg)
                                continue
                            if n_str in got_vx: continue
                            got_vx.append(n_str)
                            voltx_assigned_numbers[n_str] = chat_id
                            record_number_source(n_str, service, country)
                            total_assigned_stats += 1
                        if got_vx:
                            save_db()
                            edit_message_safe(chat_id, msg_id, build_assigned_text(service, country, got_vx[0]), reply_markup=build_assigned_kb(service, country, got_vx, ridx_kb, cc_removed=_cc_removed))
                            add_active_session(chat_id, msg_id, got_vx)
                            return
                    except Exception as e:
                        print(f"⚠️ VoltX connection failed: {str(e)[:150]}")

            # 🌟 Check YEHUB/YESMS Services as fallback (VoltX থেকে সম্পূর্ণ স্বাধীন ধাপ — VoltX কনফিগার না থাকলেও চলবে)
            if not number_obtained:
                yehub_cfg = bot_settings.get("yehub_services", {}).get(service, {}).get(country)
                if forced_opt:
                    yehub_cfg = {"range_id": forced_opt["range"], "enabled": True} if forced_opt["src"] == "yehub" else None
                if yehub_cfg and yehub_cfg.get("enabled", True) and yehub_range_ids(yehub_cfg):
                    y_panel = next((p for p in bot_settings["panels"] if p.get("type") == "YEHUB Panel" and p.get("status") == "ON" and p.get("api_key") and p.get("allocate_url")), None)
                    if y_panel:
                        edit_message(chat_id, msg_id, render_body_text("⌛ <i>Processing... Getting Number (YEHUB)...</i>"))
                        # 🌟 একবারে get_num_req("yehub") টা নাম্বার (Local batch-এর num_req-এর মতো)
                        want_y = get_num_req("yehub")
                        y_nums, y_err = [], None
                        y_ranges = yehub_range_ids(yehub_cfg); random.shuffle(y_ranges)
                        y_dead, _rr = set(), 0
                        # 🔁 একাধিক Range ID থাকলে ঘুরিয়ে-ফিরিয়ে নেয়; কোনোটা ব্যর্থ হলে বাদ দিয়ে পরেরটা চেষ্টা করে
                        for _try in range(want_y * 2 + len(y_ranges)):
                            if len(y_nums) >= want_y: break
                            live = [r for r in y_ranges if r not in y_dead]
                            if not live: break
                            rg = live[_rr % len(live)]; _rr += 1
                            y_ok, y_num, y_err = allocate_yehub_number(y_panel, rg)
                            if not (y_ok and y_num):
                                print(f"⚠️ YEHUB [{rg}] allocate failed: {y_err}")
                                y_dead.add(rg)
                                continue
                            n_str = str(y_num).replace("+", "").strip()
                            if n_str in y_nums: continue
                            y_nums.append(n_str)
                            record_number_source(n_str, service, country)
                            total_assigned_stats += 1
                        if y_nums:
                            try:
                                save_db()
                                edit_message_safe(chat_id, msg_id, build_assigned_text(service, country, y_nums[0]), reply_markup=build_assigned_kb(service, country, y_nums, ridx_kb, cc_removed=_cc_removed))
                                add_active_session(chat_id, msg_id, y_nums)
                                return
                            except Exception as e:
                                # 🛟 এই পর্যায়ে কোনো error হলেও ইউজার আর "Processing..." তে আটকে থাকবে না — নিচের out-of-stock message এ পড়বে
                                print(f"🔥 YEHUB post-allocation error: {e}")
                        else:
                            print(f"⚠️ YEHUB allocate failed: {y_err}")

            # 🧩 Multi Panels (Zenex / FastxOTP / VoltX-style / Custom ...) - last fallback source
            mp_pairs = multi_pairs(service, country)
            if forced_opt:
                mp_pairs = [(_pp, _rr) for (_pp, _rr) in mp_pairs
                            if forced_opt.get("src") == "mp" and multi_pid(_pp) == forced_opt.get("pid") and _rr == forced_opt.get("range")]
            if not number_obtained and mp_pairs:
                edit_message(chat_id, msg_id, render_body_text("⌛ <i>Processing... Getting Number...</i>"))
                try:
                    want_mp = get_num_req("multi")
                    got_mp = []
                    random.shuffle(mp_pairs)
                    mp_dead, _rr_i = set(), 0
                    for _try in range(want_mp * 2 + len(mp_pairs)):
                        if len(got_mp) >= want_mp: break
                        live = [x for x in mp_pairs if (multi_pid(x[0]), x[1]) not in mp_dead]
                        if not live: break
                        mp_p, rg = live[_rr_i % len(live)]; _rr_i += 1
                        n_str, mp_err = multi_allocate_number(mp_p, rg)
                        if not n_str:
                            print(f"⚠️ Multi[{mp_p.get('name')}] [{rg}]: {mp_err}")
                            mp_dead.add((multi_pid(mp_p), rg))
                            continue
                        if n_str in got_mp: continue
                        got_mp.append(n_str)
                        record_number_source(n_str, service, country)
                        total_assigned_stats += 1
                    if got_mp:
                        save_db()
                        edit_message_safe(chat_id, msg_id, build_assigned_text(service, country, got_mp[0]), reply_markup=build_assigned_kb(service, country, got_mp, ridx_kb, cc_removed=_cc_removed))
                        add_active_session(chat_id, msg_id, got_mp)
                        return
                except Exception as e:
                    print(f"🔥 Multi Panel allocation error: {str(e)[:150]}")

            # 🌟 VoltX আর YEHUB দুটোই ব্যর্থ হলে (বা কনফিগার করা না থাকলে) — Number out of stock
            if voltx_srv_data or mp_pairs or bot_settings.get("yehub_services", {}).get(service, {}).get(country):
                if data.startswith("c_n_"): delete_message(chat_id, msg_id)
                else: edit_message(chat_id, msg_id, render_body_text("❌ <b>Number out of stock!</b>\nTry again later."), reply_markup={"inline_keyboard": [[{"text": "❌ Close", "icon_custom_emoji_id": "5420130255174145507", "callback_data": "close_msg", "style": "danger"}]]})
            if data.startswith("c_n_"): delete_message(chat_id, msg_id)
            return

        random.shuffle(available_indices)
        
        fetched_nums = []
        for b_id, idx in available_indices:
            if len(fetched_nums) >= bot_settings["num_req"]: break
            n_obj = number_batches[b_id]["numbers"][idx]
            record_number_source(n_obj["num"], number_batches[b_id]["service"], number_batches[b_id]["country"])
            
            fetched_nums.append(n_obj["num"])
            n_obj["shares"] += 1
            n_obj["used_by"].append(chat_id)
            total_assigned_stats += 1
            
            if n_obj["shares"] >= bot_settings.get("num_share", 1):
                if n_obj["num"] not in used_numbers_list:
                    used_numbers_list.append(n_obj["num"])
        save_db()

        if not fetched_nums:
            answer_callback(call["id"], "❌ You have already taken all numbers or stock is empty!", show_alert=True)
            if data.startswith("c_n_"): delete_message(chat_id, msg_id)
            return

        app_full_name, _ = get_service_info_html(service)
        emoji_id = "5337302974806922068"
        apps_db = bot_settings.get("premium_apps", {})
        for app_key, app_data in apps_db.items():
            if service.upper() == app_key or service.upper() in app_key or app_key in service.upper():
                if str(app_data.get("id", "")).isdigit():
                    emoji_id = app_data["id"]
                    break
        kb = []
        flags_db = bot_settings.get("premium_flags", {})
        for num in fetched_nums:
            _, iso = get_flag_and_code(num)
            display_num = f"+{num}" if not num.startswith("+") else num
            
            emoji_id = "5780471598922337683" # Default Flag
            flag_char = "🌍"
            for flag_code, flag_data in flags_db.items():
                if iso == flag_data.get("iso"):
                    if str(flag_data.get("id", "")).isdigit(): emoji_id = flag_data["id"]
                    flag_char = flag_data.get("char", "🌍")
                    break
            # 🌟 নাম্বারের বাটনে দেশের flag: Premium ON হলে premium flag icon, OFF হলে সাধারণ flag emoji
            kb.append([{"text": f"{flag_char} {display_num}", "icon_custom_emoji_id": emoji_id, "copy_text": {"text": display_num}, "style": "primary"}])
            
        kb.append([{"text": "🔄 Change Number", "icon_custom_emoji_id": "5420155432272438703", "callback_data": f"c_n_{service}_{country}", "style": "danger"}])
        kb.append([{"text": "🌍 Change Country", "icon_custom_emoji_id": "5780471598922337683", "callback_data": f"g_s_{service}", "style": "success"}])
        if menu_button_on("remove_cc"):
            kb.append([{"text": "🚫 Remove CC", "icon_custom_emoji_id": "5420130255174145507", "callback_data": f"rm_cc_on|||{service}|||{country}", "style": "danger"}])
        kb.append([{"text": "📢 Otp Group", "icon_custom_emoji_id": "5190447043545438788", "url": bot_settings["otp_link"], "style": "primary"}])
                   
        c_btns = bot_settings["custom_messages"].get("get_number", {}).get("buttons", [])
        for c_b in c_btns: 
            b_copy = c_b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
            
        if _cc_removed:
            kb = _cc_apply_removed(kb, service, country)
        text_numbers = build_assigned_text(service, country, fetched_nums[0])
        # Always edit message (no new message even on Change Number)
        try:
            edit_message_safe(chat_id, msg_id, text_numbers, reply_markup={"inline_keyboard": kb})
            add_active_session(chat_id, msg_id, fetched_nums)
        except:
            # If message edit not possible (e.g. very old message), then send new message
            msg_res = send_message(chat_id, text_numbers, reply_markup={"inline_keyboard": kb})
            if msg_res and "result" in msg_res:
                add_active_session(chat_id, msg_res["result"]["message_id"], fetched_nums)

    elif data.startswith("wapp_") or data.startswith("wrej_"):
        # Admin check (need to check User ID)
        user_id_clicked = call["from"]["id"]
        if not is_admin(user_id_clicked):
            answer_callback(call["id"], "🚫 Only Bot Admins can process withdrawals!", show_alert=True)
            return
            
        action = "APPROVE" if data.startswith("wapp_") else "REJECT"
        req_id = data.replace("wapp_", "").replace("wrej_", "")
        
        if req_id in pending_withdrawals:
            req_data = pending_withdrawals[req_id]
            u_id, amt = req_data["user_id"], req_data["amount"]
            num = req_data["number"]
            full_name = req_data.get("full_name", u_id)
            
            if action == "APPROVE" and len(num) >= 7:
                masked_num = mask_number(num, user_id=u_id)
            else:
                masked_num = num
            
            status_text = "APPROVED" if action == "APPROVE" else "REJECTED"
            emoji_icon_id = "5352694861990501856" if action == "APPROVE" else "5420130255174145507"
            new_text = f"🎙 <b>WITHDRAWAL {status_text}</b>\n\n👤 <b>USER:</b> <a href='tg://user?id={u_id}'>{full_name}</a>\n💳 <b>WITHDRAWAL:</b> {amt} {get_currency()}\n🍏 <b>NUMBER:</b> <code>{masked_num}</code>\n🏦 <b>METHOD:</b> {req_data['method']}\n\n🧾 <b>REQ ID:</b> {req_id}\n👨‍⚖️ <b>PROCESSED BY ADMIN</b>"
            rendered_new_text = render_body_text(new_text)
            
            # Edit ALL sent messages (w_group + admin DMs) — remove APPROVE/REJECT buttons
            for sm in req_data.get("sent_messages", []):
                try: edit_message(sm["chat_id"], sm["message_id"], rendered_new_text)
                except: pass
            # Also edit the current message where admin clicked
            try: edit_message(chat_id, msg_id, rendered_new_text)
            except: pass
            
            if action == "REJECT":
                update_balance(u_id, amt) 
                send_message(u_id, render_body_text(f"❌ Your {amt} {get_currency()} withdrawal request was rejected. Balance refunded."))
            else:
                send_message(u_id, render_body_text(f"{PEM['ok']} Your {amt} {get_currency()} withdrawal request has been paid successfully!"))
            
            _update_local_withdrawal(req_id, {"status": "approved" if action == "APPROVE" else "rejected"})
                
            del pending_withdrawals[req_id]
        else:
            answer_callback(call["id"], "❌ Request already processed!", show_alert=True)

# ==========================================
# Polling Loop
# ==========================================
def poll_otp_with_status(number_id, num_str, owner_id, api_key):
    headers = {"X-API-Key": api_key}
    for _ in range(150): # 150 * 4 seconds = 10 Minutes Polling
        try:
            res = poll_get(f"{NEXA_BASE_URL}/api/v1/numbers/{number_id}/sms", headers=headers, timeout=10)
            data = res.json()
            if data.get("success") and data.get("otp"):
                otp = str(data["otp"])
                msg_text = data.get("message", f"Your code is {otp}")
                
                # 🌟 Fix to find OTP with dash or large OTP from full message
                extracted_otp = extract_otp_code(msg_text)
                if extracted_otp and len(extracted_otp) > len(otp):
                    otp = extracted_otp
                    
                # 🌟 Fix to detect service/app from full message
                app_name = data.get("service", "Nexa Service")
                detected_app = detect_service(msg_text)
                if detected_app:
                    app_name = detected_app
                
                unique_id = f"POLL_{number_id}_{otp}"
                if unique_id not in processed_otps:
                    _track_processed_otp(unique_id)
                    _cur_owners = find_number_owners(num_str)
                    if _cur_owners and owner_id not in _cur_owners:
                        break      # number was re-assigned to someone else meanwhile -> never send this OTP / reward to the old user

                    char, iso = get_flag_and_code(num_str)
                    app_full_name, prem_app_html = get_service_info_html(app_name, msg_text)
                    
                    global recent_traffic
                    current_time = time.time()
                    recent_traffic = [t for t in recent_traffic if current_time - t.get("time", 0) <= TRAFFIC_KEEP_SECONDS]
                    recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char, "number": num_str, "time": current_time})
                    range_hit(None, num_str, msg_text)
                    save_local_db()
                    
                    display_num = f"+{num_str}" if not str(num_str).startswith("+") else str(num_str)
                    masked = mask_number(display_num, user_id=owner_id)
                    lang = detect_language(msg_text)
                    
                    display_msg = render_body_text(f"{get_flag_info_html(display_num)} #{iso}  {prem_app_html}  <code>{masked}</code>")
                    
                    for fw in bot_settings.get("fw_groups", []):
                        display_msg_fw, kb = build_group_post(display_num, masked, iso, app_full_name, prem_app_html, msg_text, otp, lang, fw)
                        res = send_message(fw["chat_id"], display_msg_fw, reply_markup={"inline_keyboard": kb})
                        if not res.get("ok"):
                            print(f"❌ Group send failed [{fw['chat_id']}]: {res.get('description', 'Unknown error')}")
                    
                    reward = get_otp_reward_for_number(num_str, iso=iso, fallback=reward_service_candidates(app_name, app_full_name, msg_text=msg_text))
                    inbox_msg, inbox_kb = build_otp_inbox_post(app_full_name, iso, display_num, reward, otp, msg_text, lang, prem_app_html)
                    
                    if reward > 0:
                        update_balance(owner_id, reward)
                    
                    res_inbox = send_message(owner_id, inbox_msg, reply_markup={"inline_keyboard": inbox_kb})
                    if not res_inbox.get("ok"):
                        print(f"⚠️ Owner inbox send failed [{owner_id}]: {res_inbox.get('description', 'Unknown error')}")
                    
                    _increment_local_user(owner_id, "total_otps", 1)
                    _track_leaderboard_otp(owner_id)
                    try:
                        clean_poll_num = str(num_str).replace("+", "").replace(" ", "").replace("-", "").strip()
                        _track_otp_received(clean_poll_num)
                    except: pass
                break
        except: pass
        time.sleep(4)

def global_sms_listener():
    global processed_otps, recent_traffic, nexa_assigned_numbers, nexa_warmup_done
    first_run = True
    while True:
        try:
            nexa_keys = bot_settings.get("nexa_keys", [])
            for api_key in nexa_keys:
                try:
                    headers = {"X-API-Key": api_key}
                    try:
                        res = poll_get(f"{NEXA_BASE_URL}/api/v1/sms/latest", headers=headers, timeout=10)
                        data = res.json()
                    except:
                        res = poll_get(f"{NEXA_BASE_URL}/api/v1/console/logs?limit=20", headers=headers, timeout=10)
                        data = res.json()
                    if data.get("success") and "data" in data:
                        for item in data["data"]:
                            num = str(item.get("number", "")).replace("+", "")
                            msg_text = str(item.get("sms", ""))
                            
                            # 🌟 Fix to detect service/app from full message
                            app_name = item.get("app_name", "Unknown")
                            detected_app = detect_service(msg_text)
                            if detected_app:
                                app_name = detected_app
                                
                            otp = extract_otp_code(msg_text) or "CODE"
                            unique_id = f"NEXA_{num}_{item.get('id', otp)}"
                            
                            if unique_id not in processed_otps and num:
                                _track_processed_otp(unique_id)
                                range_hit(None, num, msg_text)
                                
                                # Warmup: first run me skip karo
                                if first_run:
                                    continue
                                
                                char, iso = get_flag_and_code(num)
                                app_full_name, prem_app_html = get_service_info_html(app_name, msg_text)
                                current_time = time.time()
                                
                                recent_traffic = [t for t in recent_traffic if current_time - t.get("time", 0) <= TRAFFIC_KEEP_SECONDS]
                                recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char, "number": num, "time": current_time})
                                save_local_db()
                                
                                display_num = f"+{num}" if not str(num).startswith("+") else str(num)
                                lang = detect_language(msg_text)
                                
                                _own = find_number_owners(num)        # 🔒 newest holder wins (was: oldest user who ever held the number)
                                owner_id = _own[0] if _own else None
                                
                                masked = mask_number(display_num, user_id=owner_id)
                                
                                display_msg = render_body_text(f"{get_flag_info_html(display_num)} #{iso}  {prem_app_html}  <code>{masked}</code>")
                                
                                for fw in bot_settings["fw_groups"]:
                                    display_msg_fw, kb = build_group_post(display_num, masked, iso, app_full_name, prem_app_html, msg_text, otp, lang, fw)
                                    res = send_message(fw["chat_id"], display_msg_fw, reply_markup={"inline_keyboard": kb})
                                    if not res.get("ok"):
                                        print(f"❌ Group send failed [{fw['chat_id']}]: {res.get('description', 'Unknown error')}")
                                        
                                if owner_id:
                                    reward = get_otp_reward_for_number(num, iso=iso, fallback=reward_service_candidates(app_name, app_full_name, msg_text=msg_text))
                                    inbox_msg, inbox_kb = build_otp_inbox_post(app_full_name, iso, display_num, reward, otp, msg_text, lang, prem_app_html)
                                    
                                    if reward > 0:
                                        update_balance(owner_id, reward)
                                    
                                    res_inbox = send_message(owner_id, inbox_msg, reply_markup={"inline_keyboard": inbox_kb})
                                    if not res_inbox.get("ok"):
                                        print(f"⚠️ Owner inbox send failed [{owner_id}]: {res_inbox.get('description', 'Unknown error')}")
                                    
                                    _increment_local_user(owner_id, "total_otps", 1)
                                    _track_leaderboard_otp(owner_id)
                except: continue
        except: pass
        if first_run:
            first_run = False
            nexa_warmup_done = True
            print("🧹 Nexa warmup done — old OTPs skipped, now processing new ones only.")
        time.sleep(max(1.0, float(os.environ.get("PANEL_POLL_SECONDS", "5") or 5)))

def flush_old_updates():
    """Skip all pending Telegram updates so old messages are not reprocessed on restart."""
    try:
        res = api_call("getUpdates?offset=-1&timeout=0")
        if res and "result" in res and res["result"]:
            last_id = res["result"][-1]["update_id"]
            api_call(f"getUpdates?offset={last_id + 1}&timeout=0")
            print(f"🧹 Flushed old Telegram updates (last_id={last_id})")
        else:
            print("🧹 No pending Telegram updates to flush.")
    except Exception as e:
        print(f"⚠️ Could not flush old updates: {e}")

def _run_safely(fn, arg):
    """🛟 ThreadPoolExecutor-এর ভেতরে চলা handle_message/handle_callback এ কোনো exception হলে সেটা চুপচাপ হারিয়ে যাওয়ার বদলে
    এখানে ধরে পুরো traceback print করে দেয় (Render/হোস্টিং এর Logs-এ দেখা যাবে) — নাহলে ইউজার একটা মাঝপথের মেসেজে
    (যেমন "Processing...") আটকে থাকে আর কোথাও কোনো error দেখা যায় না।"""
    try:
        fn(arg)
    except Exception:
        import traceback
        print(f"🔥 [UNCAUGHT ERROR in {fn.__name__}] " + traceback.format_exc())


# ==========================================================
# 📈 AUTO TRAFFIC  (bot_.py-র ফিচার): সার্ভিস/দেশ/রেঞ্জ লাইভ ট্রাফিক অনুযায়ী অটো সাজানো, প্যানেল লাইভ থেকে অটো-ইমপোর্ট,
#     এবং নিয়মিত OTP রিপোর্ট। কোনো পুরনো ফিচার বাদ যায়নি — এটা শুধু যোগ করা হয়েছে।
#     Admin কমান্ড:  /autotraffic  (স্ট্যাটাস)  |  /autotraffic on|off  |  /autotraffic now  |  /report  |  /report hours 5
# ==========================================================
AT_IMPORT_EVERY = 180          # সেকেন্ড: প্যানেলের লাইভ কনসোল থেকে নতুন সার্ভিস/রেঞ্জ অটো যোগ হওয়ার ব্যবধান
AT_REPORT_DEFAULT_HOURS = 5    # ঘণ্টা: রিপোর্ট ব্যবধান (Admin: /report hours N)
_AT_STATE = {"last_import": 0, "last_added": 0, "last_err": ""}
_AT_RPT_SEEN = [0.0]


def _at_enabled():
    return bool(bot_settings.get("auto_traffic", True))


def _at_cty_keys(c):
    """একটা দেশের নাম থেকে মিলানোর key-গুলো (নাম, পতাকা)।"""
    ks = {_norm_key(c)}
    try:
        fl = _flag_from_country_name(c)
        if fl and fl != "🌍":
            ks.add(fl)
    except Exception:
        pass
    return ks


def _at_scores():
    """({service_norm: hits}, {(service_norm, country_key): hits}) — গত ১ ঘণ্টায় বটে আসা OTP + প্যানেলের ক্যাশ করা লাইভ ট্রাফিক।"""
    now = time.time()
    svc, pair = {}, {}
    for t in list(recent_traffic):
        if now - t.get("time", 0) > 3600:
            continue
        s = _svc_norm(t.get("service"))
        if not s:
            continue
        svc[s] = svc.get(s, 0) + 1
        keys = set()
        if t.get("flag"):
            keys.add(t.get("flag"))
        nm = _country_name_from_iso(t.get("iso"))
        if nm:
            keys.add(_norm_key(nm))
        for k in keys:
            pair[(s, k)] = pair.get((s, k), 0) + 1
    try:      # লাইভ কনসোল ক্যাশ: যেটা বেশি সেটাই ধরা হয়
        if time.time() - _AT_LIVE.get("ts", 0) < 300:
            for k, v in _AT_LIVE["svc"].items():
                svc[k] = max(svc.get(k, 0), v)
            for k, v in _AT_LIVE["pair"].items():
                pair[k] = max(pair.get(k, 0), v)
    except Exception:
        pass
    try:      # প্যানেলের নিজের লাইভ কনসোল সংখ্যা (নেটওয়ার্ক কল ছাড়া, শুধু ক্যাশ)
        _sv_tot, _pr_tot = {}, {}
        for pid, c in list(_MP_LIVE.items()):
            if now - c.get("ts", 0) > 3600:
                continue
            for sv in c.get("svcs", []):
                s = _svc_norm(sv.get("target") or sv.get("name"))
                for r in sv.get("ranges", []):
                    tr = r.get("traffic")
                    if not tr:
                        continue
                    _sv_tot[s] = _sv_tot.get(s, 0) + tr
                    for k in _at_cty_keys(r.get("country")):
                        _pr_tot[(s, k)] = _pr_tot.get((s, k), 0) + tr
        for k, v in _sv_tot.items():
            svc[k] = max(svc.get(k, 0), v)
        for k, v in _pr_tot.items():
            pair[k] = max(pair.get(k, 0), v)
    except Exception:
        pass
    return svc, pair


def _at_find(d, s):
    """service_norm মিলানো (সম্পূর্ণ মিল, নইলে একটা অন্যটার ভেতরে)।"""
    if s in d:
        return d[s]
    tot = 0
    for k, v in d.items():
        if k and s and (k in s or s in k):
            tot += v
    return tot


def at_rank_services(names):
    """সার্ভিসের নাম-তালিকা ট্রাফিক অনুযায়ী সাজায় (বেশি উপরে)। রিটার্ন: [(name, hits)]। ট্রাফিক সমান হলে নামের ক্রমে।"""
    names = list(names)
    if not _at_enabled():
        return [(n, 0) for n in sorted(names, key=lambda x: str(x).lower())]
    svc, _ = _at_scores()
    out = [(n, int(_at_find(svc, _svc_norm(n)))) for n in names]
    out.sort(key=lambda x: (-x[1], str(x[0]).lower()))
    return out


def at_rank_countries(service, countries):
    """একটা সার্ভিসের দেশগুলো ট্রাফিক অনুযায়ী সাজায়। রিটার্ন: [(country, hits)]।"""
    countries = list(countries)
    if not _at_enabled():
        return [(c, 0) for c in countries]
    _, pair = _at_scores()
    s = _svc_norm(service)
    out = []
    for c in countries:
        best = 0
        for k in _at_cty_keys(c):
            v = pair.get((s, k), 0)
            if not v:
                for (ps, pk), pv in pair.items():
                    if pk == k and ps and s and (ps in s or s in ps):
                        v += pv
            best = max(best, v)
        out.append((c, int(best)))
    out.sort(key=lambda x: (-x[1], str(x[0]).lower()))
    return out


def at_tag(n):
    return f" 🔥{n}" if n else ""


def at_auto_import(force=False):
    """প্যানেলের লাইভ কনসোলে যে সার্ভিস/রেঞ্জে ট্রাফিক আছে সেগুলো নিজে থেকেই স্টকে যোগ করে এবং প্রতিটা দেশের ভেতরে
    বেশি ট্রাফিকের রেঞ্জ আগে বসায় — তাই নাম্বার সবসময় সবচেয়ে ব্যস্ত রেঞ্জ থেকে আসে। রিটার্ন: নতুন কয়টা রেঞ্জ যোগ হলো।"""
    if not _at_enabled() and not force:
        return 0
    added = 0
    changed = False
    try:
        if at_ensure_flags():
            changed = True
    except Exception:
        pass
    for p in multi_active_panels():
        try:
            if p.get("auto_import") is False:
                continue
            svcs, err = multi_live_catalog(p, force=True)
            if not svcs:
                if err:
                    _AT_STATE["last_err"] = str(err)[:120]
                try:      # ফলব্যাক: liveaccess-এর সব রেঞ্জ সরাসরি স্টকে
                    _a, _s, _e = multi_import_live(p)
                    if _a:
                        added += _a
                        changed = True
                    elif _e:
                        _AT_STATE["last_err"] = str(_e)[:120]
                except Exception as _ex:
                    _AT_STATE["last_err"] = str(_ex)[:120]
                continue
            pid = multi_pid(p)
            for sv in svcs:
                tgt = sv.get("target") or sv["name"]
                for r in sv["ranges"]:
                    if multi_add_live_item(pid, tgt, r["range"]) == "added":
                        added += 1
                        changed = True
            if p.get("preset") == "miahsms":      # শুধু এখন চালু সার্ভিস/রেঞ্জ রাখা হয়
                _new = {}
                for sv in svcs:
                    _t = sv.get("target") or sv["name"]
                    for r in sv["ranges"]:
                        _l = _new.setdefault(_t, {}).setdefault(r["country"], [])
                        if r["range"] not in _l:
                            _l.append(r["range"])
                _st = multi_store(pid)
                if _new and _new != _st:
                    _st.clear()
                    _st.update(_new)
                    changed = True
            st = multi_store(pid)           # দেশের ভেতরে রেঞ্জ: বেশি ট্রাফিক আগে
            for sv in svcs:
                tgt = sv.get("target") or sv["name"]
                rank = {}
                for r in sv["ranges"]:
                    rank[(r["country"], r["range"])] = r.get("traffic") or 0
                for cn, lst in (st.get(tgt) or {}).items():
                    new = sorted(lst, key=lambda x: -rank.get((cn, str(x)), 0))
                    if new != lst:
                        lst[:] = new
                        changed = True
        except Exception as e:
            _AT_STATE["last_err"] = str(e)[:120]
    _AT_STATE["last_import"] = time.time()
    _AT_STATE["last_added"] = added
    if changed:
        try:
            save_db()
        except Exception:
            pass
    return added


def at_diag_text():
    ps = multi_active_panels()
    if not ps:
        return "কোনো Multi Panel ON নেই (MiahSMS প্যানেল ON করুন)।"
    return ("Panels ON: " + ", ".join(str(x.get("name")) for x in ps) + " | শেষ ত্রুটি: " + (_AT_STATE.get("last_err") or "নেই")
            + " | শেষ অটো-যোগ: " + str(_AT_STATE.get("last_added")) + " রেঞ্জ। /autotraffic now দিয়ে আবার চেষ্টা করুন।")


# ==========================================================
# 🏳️ ১৯৫+ দেশের পতাকা (bot_.py-র দেশ-তালিকা থেকে) + 📡 লাইভ ট্রাফিক ক্যাশ + 🔄 খোলা মেনু অটো-আপডেট
# ==========================================================
_AT_COUNTRY_TABLE = "1242:BS:Bahamas|1246:BB:Barbados|1264:AI:Anguilla|1268:AG:Antigua and Barbuda|1284:VG:British Virgin Islands|1345:KY:Cayman Islands|1441:BM:Bermuda|1473:GD:Grenada|1649:TC:Turks and Caicos Islands|1664:MS:Montserrat|1721:SX:Sint Maarten|1758:LC:Saint Lucia|1767:DM:Dominica|1784:VC:Saint Vincent and the Grenadines|1809:DO:Dominican Republic|1829:DO:Dominican Republic|1849:DO:Dominican Republic|1868:TT:Trinidad and Tobago|1869:KN:Saint Kitts and Nevis|1876:JM:Jamaica|1658:JM:Jamaica|211:SS:South Sudan|212:MA:Morocco|213:DZ:Algeria|216:TN:Tunisia|218:LY:Libya|220:GM:Gambia|221:SN:Senegal|222:MR:Mauritania|223:ML:Mali|224:GN:Guinea|225:CI:Ivory Coast|226:BF:Burkina Faso|227:NE:Niger|228:TG:Togo|229:BJ:Benin|230:MU:Mauritius|231:LR:Liberia|232:SL:Sierra Leone|233:GH:Ghana|234:NG:Nigeria|235:TD:Chad|236:CF:Central African Republic|237:CM:Cameroon|238:CV:Cape Verde|239:ST:Sao Tome and Principe|240:GQ:Equatorial Guinea|241:GA:Gabon|242:CG:Republic of the Congo|243:CD:DR Congo|244:AO:Angola|245:GW:Guinea-Bissau|248:SC:Seychelles|249:SD:Sudan|250:RW:Rwanda|251:ET:Ethiopia|252:SO:Somalia|253:DJ:Djibouti|254:KE:Kenya|255:TZ:Tanzania|256:UG:Uganda|257:BI:Burundi|258:MZ:Mozambique|260:ZM:Zambia|261:MG:Madagascar|262:RE:Réunion|262269:YT:Mayotte|262639:YT:Mayotte|263:ZW:Zimbabwe|264:NA:Namibia|265:MW:Malawi|266:LS:Lesotho|267:BW:Botswana|268:SZ:Eswatini|269:KM:Comoros|290:SH:Saint Helena|291:ER:Eritrea|297:AW:Aruba|298:FO:Faroe Islands|299:GL:Greenland|350:GI:Gibraltar|351:PT:Portugal|352:LU:Luxembourg|353:IE:Ireland|354:IS:Iceland|355:AL:Albania|356:MT:Malta|357:CY:Cyprus|358:FI:Finland|359:BG:Bulgaria|370:LT:Lithuania|371:LV:Latvia|372:EE:Estonia|373:MD:Moldova|374:AM:Armenia|375:BY:Belarus|376:AD:Andorra|377:MC:Monaco|378:SM:San Marino|380:UA:Ukraine|381:RS:Serbia|382:ME:Montenegro|383:XK:Kosovo|385:HR:Croatia|386:SI:Slovenia|387:BA:Bosnia and Herzegovina|389:MK:North Macedonia|420:CZ:Czech Republic|421:SK:Slovakia|423:LI:Liechtenstein|501:BZ:Belize|502:GT:Guatemala|503:SV:El Salvador|504:HN:Honduras|505:NI:Nicaragua|506:CR:Costa Rica|507:PA:Panama|508:PM:Saint Pierre and Miquelon|509:HT:Haiti|590:GP:Guadeloupe|591:BO:Bolivia|592:GY:Guyana|593:EC:Ecuador|594:GF:French Guiana|595:PY:Paraguay|596:MQ:Martinique|597:SR:Suriname|598:UY:Uruguay|599:CW:Curaçao|670:TL:East Timor|672:NF:Norfolk Island|673:BN:Brunei|674:NR:Nauru|675:PG:Papua New Guinea|676:TO:Tonga|677:SB:Solomon Islands|678:VU:Vanuatu|679:FJ:Fiji|680:PW:Palau|681:WF:Wallis and Futuna|682:CK:Cook Islands|683:NU:Niue|685:WS:Samoa|686:KI:Kiribati|687:NC:New Caledonia|688:TV:Tuvalu|689:PF:French Polynesia|690:TK:Tokelau|691:FM:Micronesia|692:MH:Marshall Islands|850:KP:North Korea|852:HK:Hong Kong|853:MO:Macau|855:KH:Cambodia|856:LA:Laos|880:BD:Bangladesh|886:TW:Taiwan|960:MV:Maldives|961:LB:Lebanon|962:JO:Jordan|963:SY:Syria|964:IQ:Iraq|965:KW:Kuwait|966:SA:Saudi Arabia|967:YE:Yemen|968:OM:Oman|970:PS:Palestine|971:AE:UAE|972:IL:Israel|973:BH:Bahrain|974:QA:Qatar|975:BT:Bhutan|976:MN:Mongolia|977:NP:Nepal|992:TJ:Tajikistan|993:TM:Turkmenistan|994:AZ:Azerbaijan|995:GE:Georgia|996:KG:Kyrgyzstan|998:UZ:Uzbekistan|20:EG:Egypt|27:ZA:South Africa|30:GR:Greece|31:NL:Netherlands|32:BE:Belgium|33:FR:France|34:ES:Spain|36:HU:Hungary|39:IT:Italy|40:RO:Romania|41:CH:Switzerland|43:AT:Austria|44:GB:United Kingdom|45:DK:Denmark|46:SE:Sweden|47:NO:Norway|48:PL:Poland|49:DE:Germany|51:PE:Peru|52:MX:Mexico|53:CU:Cuba|54:AR:Argentina|55:BR:Brazil|56:CL:Chile|57:CO:Colombia|58:VE:Venezuela|60:MY:Malaysia|61:AU:Australia|62:ID:Indonesia|63:PH:Philippines|64:NZ:New Zealand|65:SG:Singapore|66:TH:Thailand|81:JP:Japan|82:KR:South Korea|84:VN:Vietnam|86:CN:China|90:TR:Turkey|93:AF:Afghanistan|94:LK:Sri Lanka|95:MM:Myanmar|98:IR:Iran|1:US:USA|1204:CA:Canada|1226:CA:Canada|1236:CA:Canada|1249:CA:Canada|1250:CA:Canada|1263:CA:Canada|1289:CA:Canada|1306:CA:Canada|1343:CA:Canada|1354:CA:Canada|1365:CA:Canada|1367:CA:Canada|1368:CA:Canada|1382:CA:Canada|1403:CA:Canada|1416:CA:Canada|1418:CA:Canada|1431:CA:Canada|1437:CA:Canada|1438:CA:Canada|1450:CA:Canada|1468:CA:Canada|1474:CA:Canada|1506:CA:Canada|1514:CA:Canada|1519:CA:Canada|1548:CA:Canada|1579:CA:Canada|1581:CA:Canada|1584:CA:Canada|1587:CA:Canada|1604:CA:Canada|1613:CA:Canada|1639:CA:Canada|1647:CA:Canada|1672:CA:Canada|1683:CA:Canada|1705:CA:Canada|1709:CA:Canada|1742:CA:Canada|1753:CA:Canada|1778:CA:Canada|1780:CA:Canada|1782:CA:Canada|1807:CA:Canada|1819:CA:Canada|1825:CA:Canada|1867:CA:Canada|1873:CA:Canada|1879:CA:Canada|1902:CA:Canada|1905:CA:Canada|1942:CA:Canada|7:RU:Russia|76:KZ:Kazakhstan|77:KZ:Kazakhstan|91:IN:India|92:PK:Pakistan|379:VA:Vatican City"
_AT_ALIASES = {"USA": "US", "UNITED STATES": "US", "UNITED STATES OF AMERICA": "US", "UK": "GB", "UNITED KINGDOM": "GB", "ENGLAND": "GB",
               "UAE": "AE", "UNITED ARAB EMIRATES": "AE", "RUSSIA": "RU", "RUSSIAN FEDERATION": "RU", "IVORY COAST": "CI", "COTE D'IVOIRE": "CI",
               "CZECHIA": "CZ", "CZECH REPUBLIC": "CZ", "SOUTH KOREA": "KR", "KOREA": "KR", "NORTH KOREA": "KP", "IRAN": "IR", "SYRIA": "SY",
               "VIETNAM": "VN", "LAOS": "LA", "MOLDOVA": "MD", "TANZANIA": "TZ", "BOLIVIA": "BO", "VENEZUELA": "VE", "BRUNEI": "BN",
               "EAST TIMOR": "TL", "TIMOR-LESTE": "TL", "CAPE VERDE": "CV", "CABO VERDE": "CV", "SWAZILAND": "SZ", "ESWATINI": "SZ",
               "MACEDONIA": "MK", "NORTH MACEDONIA": "MK", "CONGO": "CG", "DR CONGO": "CD", "PALESTINE": "PS", "TURKIYE": "TR", "TURKEY": "TR",
               "MYANMAR": "MM", "BURMA": "MM", "HOLLAND": "NL", "THE NETHERLANDS": "NL"}
_AT_NAME_ISO = {}
_AT_CODE_TABLE = {}


def _at_flag_of_iso(iso):
    iso = str(iso or "").upper()
    if len(iso) != 2 or not iso.isalpha():
        return "🌍"
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in iso)


def _at_load_table():
    if _AT_CODE_TABLE:
        return
    for part in _AT_COUNTRY_TABLE.split("|"):
        code, iso, name = part.split(":", 2)
        _AT_CODE_TABLE[code] = (name, iso)
        _AT_NAME_ISO.setdefault(name.upper(), iso)
    _AT_NAME_ISO.update(_AT_ALIASES)


def at_flag_by_name(name):
    """দেশের নাম -> পতাকা (premium_flags-এ না থাকলেও); না পেলে 🌍"""
    _at_load_table()
    n = re.sub(r"\s+", " ", str(name or "").strip().upper())
    iso = _AT_NAME_ISO.get(n)
    if not iso:
        for k, v in _AT_NAME_ISO.items():
            if k == n or (len(n) > 4 and (k in n or n in k)):
                iso = v
                break
    return _at_flag_of_iso(iso) if iso else "🌍"


def at_ensure_flags():
    """সব দেশ premium_flags-এ যোগ করে (যেগুলো নেই শুধু সেগুলো) — তাই যেকোনো দেশের রেঞ্জ/পতাকা কাজ করে।"""
    _at_load_table()
    changed = False
    for key in ("premium_flags", "emoji_flags_normal"):
        pf = bot_settings.setdefault(key, {})
        for code, (name, iso) in _AT_CODE_TABLE.items():
            if code not in pf:
                pf[code] = {"char": _at_flag_of_iso(iso), "iso": iso, "name": name, "id": ""}
                changed = True
    return changed


# ---------- 📡 লাইভ কনসোল ক্যাশ (bot_.py-র load_traffic-এর মতো) ----------
_AT_LIVE = {"svc": {}, "pair": {}, "ts": 0, "rows": 0, "err": ""}


def _at_first_list(d):
    if isinstance(d, list):
        return d if (not d or isinstance(d[0], dict)) else []
    if isinstance(d, dict):
        for k in ("hits", "items", "entries", "logs", "otps", "list", "feed", "data", "messages", "console", "rows"):
            v = d.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                r = _at_first_list(v)
                if r:
                    return r
        for v in d.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return v
    return []


def at_fetch_live():
    """প্যানেলের লাইভ কনসোল থেকে সার্ভিস/দেশ অনুযায়ী হিট গোনে (প্রতি ~১৫ সেকেন্ডে)।"""
    svc, pair, rows_n, err = {}, {}, 0, ""
    for p in multi_active_panels():
        path = (p.get("traffic_path") or "").strip()
        if not path:
            continue
        if "?" not in path:
            path += "?since=0&limit=200"
        data, e = multi_http(p, "GET", path, timeout=8)
        if data is None:
            err = str(e)[:100]
            continue
        lst = _at_first_list(data.get("data") if isinstance(data, dict) and data.get("data") is not None else data)
        for it in lst:
            if not isinstance(it, dict):
                continue
            num = re.sub(r"\D", "", str(multi_first(it, "number,full_number,phone,msisdn,num,to") or ""))
            rng = re.sub(r"\D", "", str(multi_first(it, "range,rng,prefix,rid") or ""))
            text = str(multi_first(it, "sms,message,text,body") or "")
            label = str(multi_first(it, "platform,sid,service,app,application,sender,cli") or "")
            s = _svc_norm(label) if label else ""
            if s in ("", "unknown", "none", "null", "na", "other"):
                s = _svc_norm(detect_service(text)) if text else ""
            digits_ = num or rng
            if not s or not digits_:
                continue
            rows_n += 1
            svc[s] = svc.get(s, 0) + 1
            try:
                ch, iso = get_flag_and_code(digits_)
                keys = {ch}
                nm = _country_name_from_iso(iso)
                if nm:
                    keys.add(_norm_key(nm))
                for k in keys:
                    pair[(s, k)] = pair.get((s, k), 0) + 1
            except Exception:
                pass
    _AT_LIVE.update({"svc": svc, "pair": pair, "ts": time.time(), "rows": rows_n, "err": err})
    return rows_n


# ---------- 🔄 খোলা থাকা মেনু (সার্ভিস/দেশ) সব ইউজারের কাছে নিজে থেকে আপডেট ----------
_AT_MENUS = {}          # (chat_id, msg_id) -> {"kind": "svc"|"cty", "service": str, "sig": str, "ts": float}
_AT_MENU_TTL = 1200
_AT_MENU_MAX = 400


def _at_services_now():
    nexa_srvs = set(bot_settings.get("nexa_services", {}).keys())
    voltx_srvs = set(bot_settings.get("voltx_services", {}).keys())
    yehub_srvs = set(bot_settings.get("yehub_services", {}).keys())
    return local_services_with_stock().union(nexa_srvs).union(voltx_srvs).union(yehub_srvs).union(multi_service_names())


def at_build_services_menu():
    all_services = _at_services_now()
    if not all_services:
        return None, None
    c_msg = bot_settings["custom_messages"].get("get_number", {})
    txt = render_body_text(c_msg.get("text", f"{PEM['pin']} Select Service"))
    apps_db = bot_settings.get("premium_apps", {})
    kb = []
    for s, _hits in at_rank_services(all_services):
        emoji_id = "5352694861990501856"
        for app_key, app_data in apps_db.items():
            if s.upper() == app_key or s.upper() in app_key or app_key in s.upper():
                if str(app_data.get("id", "")).isdigit():
                    emoji_id = app_data["id"]
                    break
        kb.append([{"text": f"{s}{at_tag(_hits)}", "icon_custom_emoji_id": emoji_id, "callback_data": f"g_s_{s}", "style": "primary"}])
    for b_ in c_msg.get("buttons", []):
        b_copy = b_.copy()
        if "style" not in b_copy:
            b_copy["style"] = "primary"
        kb.append([b_copy])
    return txt, {"inline_keyboard": kb}


def at_build_countries_menu(service):
    stock_groups = get_stock_groups(only_service=service)
    country_display = {}
    for (s_n, c_n), gdata in stock_groups.items():
        if gdata["nums"]:
            country_display[c_n] = gdata["display_country"]
    nexa_cnts = set(bot_settings.get("nexa_services", {}).get(service, {}).keys())
    voltx_cnts = set(bot_settings.get("voltx_services", {}).get(service, {}).keys())
    yehub_cnts = set(bot_settings.get("yehub_services", {}).get(service, {}).keys())
    for c in nexa_cnts.union(voltx_cnts).union(yehub_cnts).union(multi_country_names(service)):
        nk = _norm_key(c)
        if nk not in country_display:
            country_display[nk] = c.strip()
    ranked = at_rank_countries(service, list(country_display.values()))
    c_msg = bot_settings["custom_messages"].get("select_country", {})
    txt = render_body_text(c_msg.get("text", "📌 Select a country for {service}:").replace("{service}", service))
    flags_db = bot_settings.get("premium_flags", {})
    kb = []
    for c, hits in ranked:
        emoji_id = "5780471598922337683"
        for flag_code, flag_data in flags_db.items():
            iso = flag_data.get("iso", "").upper()
            name = flag_data.get("name", "").upper()
            if c.upper() == iso or c.upper() == name or c.upper() in name or name in c.upper():
                if str(flag_data.get("id", "")).isdigit():
                    emoji_id = flag_data["id"]
                    break
        group = stock_groups.get((_norm_key(service), _norm_key(c)))
        reward_val = get_otp_reward(service, country_name=c)
        btn_text = f"{_flag_from_country_name(c)} {c} ({reward_val} {get_currency()})" + at_tag(hits)
        kb.append([{"text": btn_text, "icon_custom_emoji_id": emoji_id, "callback_data": f"g_c_{service}_{c}", "style": "primary"}])
    for b_ in c_msg.get("buttons", []):
        b_copy = b_.copy()
        if "style" not in b_copy:
            b_copy["style"] = "primary"
        kb.append([b_copy])
    kb.append([{"text": "🔙 Back To Services", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_services", "style": "primary"}])
    return txt, {"inline_keyboard": kb}


def at_live_register(chat_id, msg_id, kind, service=None, txt="", kb=None):
    try:
        if not msg_id:
            return
        if len(_AT_MENUS) >= _AT_MENU_MAX:
            for k in sorted(_AT_MENUS, key=lambda x: _AT_MENUS[x]["ts"])[:50]:
                _AT_MENUS.pop(k, None)
        _AT_MENUS[(chat_id, int(msg_id))] = {"kind": kind, "service": service, "ts": time.time(),
                                             "sig": json.dumps([txt, kb], sort_keys=True, ensure_ascii=False)}
    except Exception:
        pass


def at_live_touch(chat_id, msg_id, data):
    """ইউজার অন্য কোনো বাটন চাপলে ওই মেসেজ আর অটো-আপডেট হবে না (নম্বর/OTP মেসেজ নষ্ট হওয়া ঠেকাতে)।"""
    k = (chat_id, msg_id)
    if k in _AT_MENUS and not (str(data).startswith("g_s_") or data == "back_to_services"):
        _AT_MENUS.pop(k, None)


def at_refresh_menus():
    now = time.time()
    cache = {}
    for key in list(_AT_MENUS.keys()):
        ent = _AT_MENUS.get(key)
        if not ent:
            continue
        if now - ent["ts"] > _AT_MENU_TTL:
            _AT_MENUS.pop(key, None)
            continue
        ck = (ent["kind"], ent.get("service"))
        if ck not in cache:
            try:
                cache[ck] = at_build_services_menu() if ent["kind"] == "svc" else at_build_countries_menu(ent["service"])
            except Exception as e:
                print(f"⚠️ menu build: {e}")
                cache[ck] = (None, None)
        txt, kb = cache[ck]
        if not txt or not kb:
            continue
        sig = json.dumps([txt, kb], sort_keys=True, ensure_ascii=False)
        if sig == ent["sig"]:
            continue
        res = edit_message(key[0], key[1], txt, reply_markup=kb)
        if res.get("ok"):
            ent["sig"] = sig
        else:
            d = str(res.get("description", "")).lower()
            if "not modified" in d:
                ent["sig"] = sig
            elif "not found" in d or "can't be edited" in d or "forbidden" in d or "blocked" in d:
                _AT_MENUS.pop(key, None)
        time.sleep(0.04)


def at_live_loop():
    time.sleep(3)
    n = 0
    while True:
        try:
            at_fetch_live()
            at_refresh_menus()
        except Exception as e:
            print(f"⚠️ at_live_loop: {e}")
        n += 1
        time.sleep(15)


def auto_traffic_loop():
    time.sleep(2)
    while True:
        try:
            if _at_enabled():
                at_auto_import()
        except Exception as e:
            print(f"⚠️ auto_traffic_loop: {e}")
        time.sleep(AT_IMPORT_EVERY)


# ---------- 📊 নিয়মিত OTP রিপোর্ট (bot_.py থেকে) ----------
def _rpt_state():
    return bot_settings.setdefault("auto_report", {"last": 0, "otp": {}})


def _rpt_collect():
    """recent_traffic-এ নতুন যা এসেছে সেটা রিপোর্টের কাউন্টারে যোগ করে (কোনো hook বদলানো লাগে না)।"""
    st = _rpt_state()
    if not st.get("last"):
        st["last"] = int(time.time())
    seen = _AT_RPT_SEEN[0] or float(st.get("last") or 0)
    top = seen
    for t in list(recent_traffic):
        tm = t.get("time", 0)
        if tm <= seen:
            continue
        top = max(top, tm)
        s = str(t.get("service") or "Other")
        c = _country_name_from_iso(t.get("iso")) or str(t.get("iso") or "?")
        d = st.setdefault("otp", {}).setdefault(s, {})
        d[c] = d.get(c, 0) + 1
    _AT_RPT_SEEN[0] = top


def build_auto_report(st):
    otp = st.get("otp", {})
    frm = datetime.fromtimestamp(int(st.get("last") or time.time())).strftime("%I:%M %p")
    to = datetime.now().strftime("%I:%M %p, %d %b")
    total = sum(sum(v.values()) for v in otp.values())
    hrs = bot_settings.get("report_hours", AT_REPORT_DEFAULT_HOURS)
    t = f"📊 <b>{hrs} ঘণ্টার OTP রিপোর্ট</b>\n━━━━━━━━━━━━━━━━━━━━━━\n🕒 {frm} → {to}\n🔑 <b>মোট OTP:</b> <code>{total}</code>\n\n"
    if not total:
        return t + "😔 এই সময়ে কোনো OTP আসেনি।"
    by_country = {}
    for s, v in sorted(otp.items(), key=lambda kv: -sum(kv[1].values())):
        cnt = sum(v.values())
        pct = int(round(cnt / total * 100))
        t += f"━━━━━━━━━━━━━━━━━━━━━━\n<b>{html.escape(s)}</b> — <code>{cnt}</code> ({pct}%)\n"
        for c, n in sorted(v.items(), key=lambda kv: -kv[1])[:8]:
            t += f"   • {html.escape(c)} — <code>{n}</code>\n"
            by_country[c] = by_country.get(c, 0) + n
    t += "\n━━━━━━━━━━━━━━━━━━━━━━\n🌍 <b>সব সার্ভিস মিলিয়ে দেশ অনুযায়ী</b>\n"
    for c, n in sorted(by_country.items(), key=lambda kv: -kv[1])[:12]:
        t += f"   • {html.escape(c)} — <code>{n}</code> ({int(round(n / total * 100))}%)\n"
    return t


def report_send_now(reset=True):
    _rpt_collect()
    st = _rpt_state()
    text = build_auto_report(st)[:4000]
    targets = set(int(a) for a in (bot_settings.get("admins") or []) if str(a).lstrip("-").isdigit())
    targets.add(int(OWNER_ID))
    for a in targets:
        try:
            send_message(a, text)
        except Exception:
            pass
    if reset:
        bot_settings["auto_report"] = {"last": int(time.time()), "otp": {}}
        try:
            save_db()
        except Exception:
            pass


def report_loop():
    while True:
        try:
            time.sleep(60)
            _rpt_collect()
            if not bot_settings.get("report_on", True):
                continue
            st = _rpt_state()
            hrs = float(bot_settings.get("report_hours", AT_REPORT_DEFAULT_HOURS) or AT_REPORT_DEFAULT_HOURS)
            if time.time() - int(st.get("last") or time.time()) >= hrs * 3600:
                report_send_now(True)
        except Exception as e:
            print(f"⚠️ report_loop: {e}")


def at_admin_command(chat_id, text):
    """/autotraffic , /report — রিটার্ন True যদি কমান্ডটা এখানে হ্যান্ডেল হয়ে থাকে।"""
    parts = text.strip().split()
    cmd = parts[0].lower().split("@")[0]
    arg = [x.lower() for x in parts[1:]]
    if cmd == "/autotraffic":
        if arg and arg[0] in ("on", "off"):
            bot_settings["auto_traffic"] = (arg[0] == "on")
            save_db()
        elif arg and arg[0] == "now":
            n = at_auto_import(force=True)
            send_message(chat_id, f"✅ অটো-ইমপোর্ট চলেছে — নতুন রেঞ্জ যোগ: <b>{n}</b>")
            return True
        svc, _ = _at_scores()
        top = sorted(svc.items(), key=lambda kv: -kv[1])[:8]
        txt = (f"📈 <b>Auto Traffic:</b> {'ON ✅' if _at_enabled() else 'OFF ⛔'}\n"
               f"🔁 অটো-ইমপোর্ট প্রতি {AT_IMPORT_EVERY} সে. | শেষ যোগ: {_AT_STATE['last_added']} রেঞ্জ\n"
               + (f"⚠️ {html.escape(_AT_STATE['last_err'])}\n" if _AT_STATE["last_err"] else "")
               + "🏆 এখন সবার উপরে:\n" + ("\n".join(f"  {i}. {html.escape(k)} — {v}" for i, (k, v) in enumerate(top, 1)) or "  (ট্রাফিক নেই)")
               + "\n\n<code>/autotraffic on|off|now</code>")
        send_message(chat_id, txt)
        return True
    if cmd == "/report":
        if arg and arg[0] == "hours" and len(arg) > 1:
            try:
                bot_settings["report_hours"] = max(1, min(48, int(arg[1])))
                bot_settings["report_on"] = True
                save_db()
                send_message(chat_id, f"✅ রিপোর্ট এখন প্রতি {bot_settings['report_hours']} ঘণ্টায়।")
            except ValueError:
                send_message(chat_id, "ব্যবহার: /report hours 5")
        elif arg and arg[0] in ("on", "off"):
            bot_settings["report_on"] = (arg[0] == "on")
            save_db()
            send_message(chat_id, "✅ রিপোর্ট " + ("চালু" if bot_settings["report_on"] else "বন্ধ"))
        else:
            report_send_now(reset=False)
        return True
    return False


def ensure_miahsms_panel():
    """প্রথম ফাইল (bot_.py)-এর MiahSMS API বটে নিজে থেকেই সেট থাকে: প্যানেল না থাকলে বানায় (ON), থাকলে endpoint-গুলো ঠিক করে দেয়।
    API key/URL বদলানোর দরকার নেই (চাইলে MIAHSMS_API_KEY / MIAHSMS_BASE_URL environment দিয়ে বদলানো যায়)।"""
    try:
        panels = bot_settings.setdefault("panels", [])
        cur = None
        for p in panels:
            if p.get("type") == MULTI_TYPE and (p.get("preset") == "miahsms" or "miahsms.com" in str(p.get("base_url") or "")):
                cur = p
                break
        pr = MULTI_PRESETS["miahsms"]
        if cur is None:
            cur = multi_new_panel("MiahSMS", "miahsms")
            cur["pid"] = "miahsms"
            cur["status"] = "ON"
            panels.append(cur)
            print("✅ MiahSMS panel created automatically (ON)")
        else:
            key = cur.get("api_key") or pr["api_key"]
            multi_apply_preset(cur, "miahsms")
            cur["api_key"] = key
        if not cur.get("api_key"):
            cur["api_key"] = pr["api_key"]
        cur["live_only"] = False          # liveaccess-এ যা চালু আছে সবই দেখাবে; ট্রাফিক শুধু সাজানোর জন্য
        multi_pid(cur)
        save_db()
    except Exception as e:
        print(f"⚠️ ensure_miahsms_panel: {e}")


def main():
    global BOT_USERNAME
    res = api_call("getMe")
    if res.get("ok"): BOT_USERNAME = res["result"]["username"]
    print(f"🤖 Bot is starting... @{BOT_USERNAME}")

    # 🛟 এই বট polling (getUpdates) মোডে চলে — কোনো webhook সেট করা থাকলে সেটা getUpdates-কে ব্লক করে দেয়
    # (Telegram একসাথে দুটো চালায় না)। তাই startup-এ নিজে থেকেই যেকোনো webhook মুছে ফেলা হয়, ম্যানুয়ালি deleteWebhook
    # করার দরকার নেই — /start কাজ না করলে এটাই প্রথম সন্দেহের জায়গা ছিল।
    wh_res = api_call("deleteWebhook", {"drop_pending_updates": False})
    if wh_res.get("ok"):
        print("🧹 Webhook cleared (if any was set) — polling mode active.")
    else:
        print(f"⚠️ deleteWebhook failed: {wh_res}")

    # 📋 Telegram-এর নিজস্ব "Menu" বাটনে /start কমান্ড দেখানো
    try:
        api_call("setMyCommands", {
            "commands": [{"command": "start", "description": "Restart bot"}]
        })
    except Exception as e:
        print(f"⚠️ setMyCommands failed: {e}")
    
    # 🧹 Flush old updates BEFORE starting background threads
    flush_old_updates()
    
    try:
        at_ensure_flags()
    except Exception as _fe:
        print(f"⚠️ flags: {_fe}")
    ensure_miahsms_panel()
    try:    # সেভ করা পুরনো লিংক থাকলেও সবসময় নতুন লিংক ব্যবহার হবে
        bot_settings["support_link"] = FIXED_SUPPORT_LINK
        bot_settings["vpn_proxy_link"] = FIXED_VPN_LINK
        save_db()
    except Exception as _le:
        print(f"⚠️ link override: {_le}")
    threading.Thread(target=panel_monitor_thread, daemon=True).start()
    threading.Thread(target=global_sms_listener, daemon=True).start()
    threading.Thread(target=auto_traffic_loop, daemon=True).start()
    threading.Thread(target=at_live_loop, daemon=True).start()
    threading.Thread(target=report_loop, daemon=True).start()
    print("📡 Background APIs & Global SMS Listener Started!")
    
    # 🌟 PRO-LEVEL FAST SYSTEM: 500 Workers Pool
    executor = ThreadPoolExecutor(max_workers=500)
    
    offset = None
    _poll_fails = 0
    while True:
        try:
            updates = api_call(f"getUpdates?timeout=25&offset={offset}", timeout=35)
            if not updates or "result" not in updates:
                if not (updates and "Conflict" in str(updates.get("description", ""))):
                    _poll_fails += 1
                    _reset_tg_poll_session()                       # fresh connection
                    if _poll_fails >= 2:
                        print(f"⚠️ Telegram polling failed {_poll_fails}x in a row - connection to api.telegram.org from this server is unstable")
                    time.sleep(min(1.0 * _poll_fails, 5.0))
            else:
                _poll_fails = 0
            if updates and "result" in updates:
                for update in updates["result"]:
                    offset = update["update_id"] + 1
                    if "message" in update: 
                        executor.submit(_run_safely, handle_message, update["message"])
                    elif "callback_query" in update: 
                        executor.submit(_run_safely, handle_callback, update["callback_query"])
            elif updates and not updates.get("ok") and "Conflict" in str(updates.get("description", "")):
                # 🛟 একই BOT_TOKEN দিয়ে অন্য কোথাও আরেকটা instance চলছে (duplicate deploy/local run/পুরনো hosting) —
                # এটা কোডের বাগ না, operational। দ্রুত repeat করে log spam করার বদলে একটু থেমে আবার চেষ্টা করা হয়।
                print("⚠️ Another bot instance is polling with the same BOT_TOKEN — waiting 10s before retry. "
                      "Stop the duplicate instance (local run / old Render deploy / another host) if this repeats.")
                time.sleep(10)
        except Exception as e:
            print(f"⚠️ getUpdates loop error: {e}")
            time.sleep(2)

# ==========================================
# Keep-Alive Web Server (UptimeRobot ping)
# ==========================================
class KeepAliveHandler(BaseHTTPRequestHandler):
    timeout = 30  # ঝুলে থাকা connection যেন thread আটকে না রাখে
    def do_GET(self):
        if self.path.startswith("/panelhook/"):                  # a panel's "test URL" button
            hook_hit("GET", self.path, self.headers)
            _u = urlparse(self.path)
            _parts = _u.path.split("/")
            _q = {k: v[0] for k, v in parse_qs(_u.query).items()}
            if _q and len(_parts) >= 4:                          # GET with parameters = browser test / panels that send webhooks as GET
                _code, _text = multi_hook_receive(_parts[2], _parts[3], _q, _u.query)
                return self._hook_reply(_code, _text)
            return self._hook_reply(200, "webhook endpoint is alive (POST JSON, or GET with ?num=..&sms=..)")
        if staff_console and staff_console.handle(self, "GET"):  # 🖥 /admin → Staff Console
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(("Bot is running! build=" + BUILD_ID).encode())
    def _hook_reply(self, code, text):
        body = json.dumps({"ok": code == 200, "message": text}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = urlparse(self.path).path
        if path.startswith("/panelhook/"):                      # panel webhook (push) -> OTP forwarded to the groups
            parts = path.split("/")
            hook_hit("POST", self.path, self.headers)
            try:
                n = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                n = 0
            if len(parts) < 4 or n > 65536:
                return self._hook_reply(400 if n <= 65536 else 413, "bad request")
            if n > 0:
                raw = self.rfile.read(n)
            elif "chunked" in str(self.headers.get("Transfer-Encoding", "")).lower():     # some senders (Node/axios streams) use chunked bodies
                raw = b""
                try:
                    while len(raw) < 65536:
                        size = int((self.rfile.readline(64).strip() or b"0").split(b";")[0], 16)
                        if size <= 0:
                            break
                        raw += self.rfile.read(size)
                        self.rfile.readline(4)
                except Exception:
                    pass
            else:
                raw = b""
            payload = hook_parse_body(raw.decode("utf-8", "replace"))
            code, text = multi_hook_receive(parts[2], parts[3], payload, raw.decode("utf-8", "replace"))
            return self._hook_reply(code, text)
        if staff_console and staff_console.handle(self, "POST"):
            return
        self.send_response(404)
        self.end_headers()
    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()
    def log_message(self, format, *args):
        pass  # লগ স্প্যাম বন্ধ

def run_keep_alive():
    if _EARLY["server"] is not None:                      # already listening since the start - just hand over to the real handler
        _EARLY["ready"] = True
        return
    # 🌟 Render (এবং অন্য অনেক হোস্টিং) নিজের PORT env var দেয় — সেটা থাকলে সেটাই, না থাকলে 8000 (local/অন্যান্য হোস্ট)
    port = int(os.environ.get("PORT") or os.environ.get("SERVER_PORT") or 8000)
    # 🖥 Threading server: Console-এর কোনো ধীর কাজ (যেমন Test Connection) UptimeRobot ping আটকে দেবে না
    server = ThreadingHTTPServer(("0.0.0.0", port), KeepAliveHandler)
    server.daemon_threads = True
    server.serve_forever()

if __name__ == "__main__":
    if staff_console:
        try:
            staff_console.attach(sys.modules[__name__])
        except Exception as _e:
            print(f"⚠️ Staff Console attach failed (বট স্বাভাবিক চলবে): {_e}")
    threading.Thread(target=run_keep_alive, daemon=True).start()
    print(f"🌐 Keep-Alive server started on port {int(os.environ.get('PORT', 8000))}")
    main()