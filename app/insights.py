#!/usr/bin/env python3
"""
Insights
========
One small service that shows, for whatever containers or pods run on the server:

  * Services  - every container: up / degraded / down / missing,
                uptime, restarts, CPU, memory, errors in the last hour and a
                24-hour availability strip.
  * Logs      - the logs of every container, searchable, with a TENANT filter.
  * Tenants   - log volume and error count per tenant.

How it works
------------
* Reads the Docker Engine API (GET requests only) for container state and for
  the log streams.  Nothing is installed in, or changed on, other containers.
* Every log record is tagged with service, level, trace id and tenant, then
  stored in a local SQLite file (/data/insights.db).  No Grafana, Loki or
  Prometheus.
* Tenant tagging, in this order:
    1. an explicit marker in the line (realmName=, /realms/<x>, tenant=, ...)
    2. a configured tenant name appearing as a word (INSIGHTS_TENANTS)
    3. trace correlation: a line with no tenant inherits the tenant of another
       line that carries the same trace id (and earlier lines of that trace
       are back-filled), so a whole request is attributed to its tenant even
       when only the gateway line names it.
* Login is a separate username / password (not Keycloak).  Optional tenant
  accounts can only ever read their own tenant's lines - enforced here on the
  server, not in the browser.

Standard library only.
"""
import base64
import hashlib
import hmac
import http.client
import json
import os
import queue
import re
import secrets
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.parse
from collections import OrderedDict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def env(name, default=""):
    return os.environ.get(name, default).strip()


def env_list(name, default=""):
    return [x.strip() for x in re.split(r"[,\s]+", env(name, default)) if x.strip()]


# ----------------------------------------------------------------------------
# configuration
# ----------------------------------------------------------------------------
PORT = int(env("INSIGHTS_PORT", "9420"))
BASE = "/" + env("INSIGHTS_BASE_PATH", "/insights").strip("/")
DATA_DIR = env("INSIGHTS_DATA", "/data")
# The pages (index.html, app.js, app.css) served at /insights/ by this same service.
# INSIGHTS_UI=false turns the pages off and leaves the API only.
UI_DIR = env("INSIGHTS_UI_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ui")
UI_ENABLED = env("INSIGHTS_UI", "true").lower() not in ("false", "0", "no", "off") and os.path.isfile(os.path.join(UI_DIR, "index.html"))
UI_TYPES = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}
DOCKER_SOCK = env("DOCKER_SOCK", "/var/run/docker.sock")
DOCKER_HOST = env("DOCKER_HOST", "")                       # e.g. tcp://socket-proxy:2375
# No service names are built in: whatever containers (or pods) exist on the server are shown.
NETWORK = env("INSIGHTS_NETWORK")                          # optional: only containers on this Docker network
SELF_NAME = env("INSIGHTS_SELF", "insights")               # its own container is left out (also recognised by id)
SELF_ID = env("HOSTNAME")                                  # inside a container this is the short container id
EXPECTED = env_list("INSIGHTS_EXPECTED")                   # optional: names to report as "Not found" when absent
POLL_SECONDS = int(env("INSIGHTS_POLL_SECONDS", "10"))

# Where the services run.  "auto": Kubernetes when started inside a pod, otherwise Docker.
K8S_SA = "/var/run/secrets/kubernetes.io/serviceaccount"
K8S_API = env("INSIGHTS_K8S_API") or (
    "https://%s:%s" % (("[%s]" % env("KUBERNETES_SERVICE_HOST")) if ":" in env("KUBERNETES_SERVICE_HOST") else env("KUBERNETES_SERVICE_HOST"),
                       env("KUBERNETES_SERVICE_PORT", "443")) if env("KUBERNETES_SERVICE_HOST") else "")
PLATFORM = env("INSIGHTS_PLATFORM", "auto").lower()
if PLATFORM not in ("docker", "kubernetes"):
    PLATFORM = "kubernetes" if K8S_API else "docker"


def _own_namespace():
    try:
        with open(K8S_SA + "/namespace") as fh:
            return fh.read().strip()
    except OSError:
        return "default"


K8S_NAMESPACES = env_list("INSIGHTS_NAMESPACE") or [_own_namespace()]      # one or more, comma separated
K8S_APP_LABELS = env_list("INSIGHTS_K8S_APP_LABELS", "app.kubernetes.io/name app k8s-app")
K8S_SELECTOR = env("INSIGHTS_K8S_LABEL_SELECTOR")                           # optional, e.g. app.kubernetes.io/part-of=myapp

RETENTION_DAYS = float(env("INSIGHTS_LOG_RETENTION_DAYS", "30"))
MAX_DB_MB = int(env("INSIGHTS_MAX_DB_MB", "2048"))
BACKFILL_SECONDS = int(env("INSIGHTS_BACKFILL_SECONDS", "3600"))
MAX_RECORD_BYTES = 32 * 1024

ADMIN_USER = env("INSIGHTS_USER", "insights-admin")
ADMIN_PASSWORD = os.environ.get("INSIGHTS_PASSWORD", "")
TENANT_USERS_RAW = os.environ.get("INSIGHTS_TENANT_USERS", "")   # user:password:tenant;user2:...
SESSION_HOURS = float(env("INSIGHTS_SESSION_HOURS", "8"))
# auto: the session cookie is marked Secure when the request came through https (nginx), and left
# plain for direct http access such as http://<server-ip>:9420/.  true / false force one.
COOKIE_SECURE = env("INSIGHTS_COOKIE_SECURE", "auto").lower()
COOKIE = "insights_session"
# Tenant isolation by portal address: on  <tenant>.<INSIGHTS_PORTAL_DOMAIN>  every session is
# pinned to <tenant>.  Hosts in INSIGHTS_ADMIN_HOSTS (and hosts outside the domain) are not pinned.
PORTAL_DOMAIN = env("INSIGHTS_PORTAL_DOMAIN").lower().strip(".")
ADMIN_HOSTS = set(h.lower() for h in env_list("INSIGHTS_ADMIN_HOSTS"))

# Portal single sign-on: the portal page hands over the signed-in user's own Keycloak access
# token; it is verified with Keycloak and the user's realm becomes the tenant.
SSO_ENABLED = env("INSIGHTS_SSO", "true").lower() not in ("false", "0", "no", "off")
AUTH_HOST = re.sub(r"^https?://", "", env("AUTH_SERVER_URL")).split("/")[0].split(":")[0].lower()
AUTH_PORT = int(env("INSIGHTS_AUTH_PORT", "8443"))
AUTH_CONNECT = env("INSIGHTS_AUTH_CONNECT")                 # optional, e.g. https://authentication:8443
SSO_TLS_VERIFY = env("INSIGHTS_SSO_TLS_VERIFY", "true").lower() not in ("false", "0", "no", "off")
SSO_CA_FILE = env("INSIGHTS_SSO_CA_FILE")
SSO_ROLE = env("INSIGHTS_SSO_ROLE")                         # e.g. Admin; empty = any signed-in portal user
ADMIN_REALMS = set(r.lower() for r in env_list("INSIGHTS_ADMIN_REALMS", "master"))

# Shared platform services (database, web server, config server ...) write lines that belong to no
# tenant.  Tenant users normally see only lines labelled with their tenant; for the services listed
# here they also see the unlabelled lines.  Lines labelled with another tenant stay hidden.
SHARED_SERVICES = [x for x in env_list("INSIGHTS_SHARED_SERVICES") if re.match(r"^[A-Za-z0-9_.-]{1,64}$", x)]

KNOWN_TENANTS = [t.lower() for t in env_list("INSIGHTS_TENANTS")]
IGNORE_TENANTS = set(t.lower() for t in env_list(
    "INSIGHTS_IGNORE_TENANTS", "master null none undefined true false unknown default"))
ALIASES = {}
for pair in env_list("INSIGHTS_TENANT_ALIASES"):               # 12=tenant-a,<uuid>=tenant-b
    if "=" in pair:
        k, v = pair.split("=", 1)
        ALIASES[k.strip().lower()] = v.strip().lower()

_NAME = r"([A-Za-z0-9][A-Za-z0-9_.-]{0,63})"
TENANT_PATTERNS = [
    re.compile(r"(?i)\brealmName[\"']?\s*[=:]\s*[\"']?" + _NAME),
    re.compile(r"(?i)/realms/" + _NAME),
    re.compile(r"(?i)\b(?:x-tenant(?:-id)?|tenant[_-]?(?:id|name|code)?|realm(?:[_-]?id)?|organization|org[_-]?id)"
               r"[\"']?\s*[=:]\s*[\"']?" + _NAME),
]
for extra in [x for x in os.environ.get("INSIGHTS_TENANT_REGEX", "").split("||") if x.strip()]:
    TENANT_PATTERNS.insert(0, re.compile(extra.strip()))       # must have one capture group
KNOWN_RE = (re.compile(r"(?i)(?<![A-Za-z0-9_-])(" + "|".join(re.escape(t) for t in KNOWN_TENANTS) + r")(?![A-Za-z0-9_-])")
            if KNOWN_TENANTS else None)

TRACE_PATTERNS = [
    re.compile(r"\[[\w.-]*,([0-9a-f]{16,32}),[0-9a-f]{8,16}"),          # Spring: [app,traceId,spanId]
    re.compile(r"(?i)\btrace[_-]?id[\"']?\s*[=:]\s*[\"']?([0-9a-f]{16,32})"),
    re.compile(r"(?i)\brequest[_-]?id[\"']?\s*[=:]\s*[\"']?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"),  # request-id=<uuid>
]
LEVEL_WORD = re.compile(r"\b(TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL|SEVERE|CRITICAL)\b")
LEVEL_TAG = re.compile(r"(?i)(?:\[|level=|\"level\":\s*\")(trace|debug|info|notice|warn|warning|error|err|fatal|crit|critical|severe|emerg|alert)\b")
PG_LEVEL = re.compile(r"\b(LOG|NOTICE|WARNING|ERROR|FATAL|PANIC|STATEMENT|DETAIL|HINT):")
ACCESS_STATUS = re.compile(r"\" (\d{3}) \d+")
LEVEL_MAP = {"WARNING": "WARN", "SEVERE": "ERROR", "ERR": "ERROR", "CRIT": "FATAL", "CRITICAL": "FATAL",
             "EMERG": "FATAL", "ALERT": "FATAL", "PANIC": "FATAL", "NOTICE": "INFO", "LOG": "INFO",
             "STATEMENT": "INFO", "DETAIL": "INFO", "HINT": "INFO"}
LEVELS = ["TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL"]
CONTINUATION = re.compile(r"^(\s+\S|Caused by:|\.\.\. \d+ (more|common frames)|[\w.$]+(Exception|Error)(:|$))")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SAFE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
RELATIVE = re.compile(r"^(\d+)([smhd])$")
UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}

STOP = threading.Event()


def log(msg):
    print("%s [insights] %s" % (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), msg), flush=True)


# ----------------------------------------------------------------------------
# Docker Engine API (read only: this file issues GET requests and nothing else)
# ----------------------------------------------------------------------------
class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=None):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


def docker_conn(timeout):
    if DOCKER_HOST.startswith("tcp://"):
        host, _, port = DOCKER_HOST[6:].partition(":")
        return http.client.HTTPConnection(host, int(port or 2375), timeout=timeout)
    return UnixHTTPConnection(DOCKER_SOCK, timeout=timeout)


def docker_get(path, timeout=10):
    conn = docker_conn(timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise RuntimeError("docker %s -> %s %s" % (path, resp.status, body[:120]))
        return json.loads(body)
    finally:
        conn.close()


def _read_exact(resp, n):
    buf = b""
    while len(buf) < n:
        chunk = resp.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def log_frames(resp, tty):
    """Yield (stream, bytes).  Non-TTY containers use Docker's 8-byte frame header."""
    if tty:
        while True:
            chunk = resp.read1(65536)
            if not chunk:
                return
            yield "stdout", chunk
    while True:
        hdr = _read_exact(resp, 8)
        if hdr is None:
            return
        size = int.from_bytes(hdr[4:8], "big")
        data = _read_exact(resp, size) if size else b""
        if data is None:
            return
        yield ("stderr" if hdr[0] == 2 else "stdout"), data


def parse_docker_ts(text):
    """'2026-11-11T10:00:00.123456789Z' -> (epoch_seconds, nanos) or None."""
    try:
        head, _, frac = text.rstrip("Z").partition(".")
        sec = int(datetime.strptime(head[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
        frac = re.sub(r"[^0-9].*$", "", frac)
        return sec, int((frac + "000000000")[:9]) if frac else 0
    except Exception:
        return None


# ----------------------------------------------------------------------------
# classification: level, trace id, tenant
# ----------------------------------------------------------------------------
def norm_tenant(value):
    if not value:
        return ""
    v = value.strip().strip(".,;:)]}\"'").lower()
    v = ALIASES.get(v, v)
    if not v or v in IGNORE_TENANTS or not SAFE.match(v):
        return ""
    return v


def detect_level(msg, stream):
    head = msg[:300]
    m = LEVEL_WORD.search(head)
    if m:
        lv = m.group(1)
        return LEVEL_MAP.get(lv, lv)
    m = LEVEL_TAG.search(head)
    if m:
        lv = m.group(1).upper()
        return LEVEL_MAP.get(lv, lv)
    m = PG_LEVEL.search(head)
    if m:
        lv = m.group(1)
        return LEVEL_MAP.get(lv, lv)
    m = ACCESS_STATUS.search(head)
    if m:
        code = int(m.group(1))
        return "ERROR" if code >= 500 else "WARN" if code >= 400 else "INFO"
    return "INFO"


def detect_trace(msg):
    for p in TRACE_PATTERNS:
        m = p.search(msg, 0, 600)
        if m:
            return m.group(1)
    return ""


def detect_tenant(msg):
    head = msg[:4000]
    if head.startswith("{"):
        try:
            obj = json.loads(msg)
            for key in ("tenant", "tenantName", "tenantId", "tenant_id", "realm", "realmName"):
                t = norm_tenant(str(obj.get(key) or ""))
                if t:
                    return t
        except Exception:
            pass
    for p in TENANT_PATTERNS:
        for m in p.finditer(head):
            t = norm_tenant(m.group(1))
            if t:
                return t
    if KNOWN_RE:
        m = KNOWN_RE.search(head)
        if m:
            return norm_tenant(m.group(1))
    return ""


class TraceMap:
    """trace id -> tenant, bounded."""

    def __init__(self, size=50000):
        self.size, self.map, self.lock = size, OrderedDict(), threading.Lock()

    def get(self, trace):
        with self.lock:
            return self.map.get(trace, "")

    def put(self, trace, tenant):
        """Returns True the first time this trace gets a tenant."""
        with self.lock:
            new = trace not in self.map
            self.map[trace] = tenant
            self.map.move_to_end(trace)
            if len(self.map) > self.size:
                self.map.popitem(last=False)
            return new


TRACES = TraceMap()


# ----------------------------------------------------------------------------
# storage
# ----------------------------------------------------------------------------
DB_PATH = os.path.join(DATA_DIR, "insights.db")
WRITES = queue.Queue(maxsize=200000)
DROPPED = [0]

SCHEMA = """
CREATE TABLE IF NOT EXISTS logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, service TEXT NOT NULL, level TEXT NOT NULL,
  tenant TEXT NOT NULL DEFAULT '', trace TEXT NOT NULL DEFAULT '', stream TEXT NOT NULL DEFAULT '', msg TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS logs_ts ON logs(ts);
CREATE INDEX IF NOT EXISTS logs_tenant_ts ON logs(tenant, ts);
CREATE INDEX IF NOT EXISTS logs_service_ts ON logs(service, ts);
CREATE INDEX IF NOT EXISTS logs_trace ON logs(trace) WHERE trace <> '';
CREATE TABLE IF NOT EXISTS positions(service TEXT PRIMARY KEY, sec INTEGER NOT NULL, nanos INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS uptime(ts INTEGER NOT NULL, service TEXT NOT NULL, up INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS uptime_ts ON uptime(ts);
CREATE TABLE IF NOT EXISTS metrics(ts INTEGER NOT NULL, service TEXT NOT NULL, cpu REAL, mem INTEGER, restarts INTEGER);
CREATE INDEX IF NOT EXISTS metrics_ts ON metrics(ts);
CREATE TABLE IF NOT EXISTS host(ts INTEGER NOT NULL, cpu REAL, mem REAL, disk REAL, swap REAL, load1 REAL);
CREATE INDEX IF NOT EXISTS host_ts ON host(ts);
"""


def db_connect():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def enqueue(item):
    try:
        if item[0] == "log":
            WRITES.put(item, timeout=60)      # a large first read waits for the writer instead of dropping lines
        else:
            WRITES.put_nowait(item)
    except queue.Full:
        DROPPED[0] += 1


def writer_loop():
    con = db_connect()
    con.executescript(SCHEMA)
    last_trim = 0
    while not STOP.is_set():
        batch = []
        try:
            batch.append(WRITES.get(timeout=1))
            while len(batch) < 2000:
                batch.append(WRITES.get_nowait())
        except queue.Empty:
            pass
        try:
            if batch:
                with con:
                    for kind, payload in batch:
                        if kind == "log":
                            con.execute("INSERT INTO logs(ts,service,level,tenant,trace,stream,msg) VALUES(?,?,?,?,?,?,?)", payload)
                        elif kind == "pos":
                            con.execute("INSERT INTO positions(service,sec,nanos) VALUES(?,?,?) "
                                        "ON CONFLICT(service) DO UPDATE SET sec=excluded.sec, nanos=excluded.nanos", payload)
                        elif kind == "backfill":
                            trace, tenant = payload
                            con.execute("UPDATE logs SET tenant=? WHERE trace=? AND tenant='' AND ts>=?",
                                        (tenant, trace, time.time() - 900))
                        elif kind == "uptime":
                            con.executemany("INSERT INTO uptime(ts,service,up) VALUES(?,?,?)", payload)
                        elif kind == "metrics":
                            con.executemany("INSERT INTO metrics(ts,service,cpu,mem,restarts) VALUES(?,?,?,?,?)", payload)
                        elif kind == "host":
                            con.execute("INSERT INTO host(ts,cpu,mem,disk,swap,load1) VALUES(?,?,?,?,?,?)", payload)
            if time.time() - last_trim > 600:
                last_trim = time.time()
                with con:
                    con.execute("DELETE FROM logs WHERE ts < ?", (time.time() - RETENTION_DAYS * 86400,))
                    con.execute("DELETE FROM uptime WHERE ts < ?", (int(time.time()) - 31 * 86400,))
                    con.execute("DELETE FROM positions WHERE sec < ?", (int(time.time()) - 35 * 86400,))
                    con.execute("DELETE FROM metrics WHERE ts < ?", (int(time.time()) - 31 * 86400,))
                    con.execute("DELETE FROM host WHERE ts < ?", (int(time.time()) - 31 * 86400,))
                size_mb = (os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0) / 1048576
                if size_mb > MAX_DB_MB:
                    row = con.execute("SELECT min(id), max(id) FROM logs").fetchone()
                    if row and row[0] is not None:
                        cut = row[0] + (row[1] - row[0]) // 5
                        with con:
                            con.execute("DELETE FROM logs WHERE id < ?", (cut,))
                        log("log store over %d MB: removed the oldest 20%% of records" % MAX_DB_MB)
        except Exception as exc:
            log("writer error: %r" % (exc,))
            time.sleep(1)


# ----------------------------------------------------------------------------
# log collection
# ----------------------------------------------------------------------------
class Assembler:
    """Joins continuation lines (stack traces) into one record per container."""

    def __init__(self, service):
        self.service, self.lock = service, threading.Lock()
        self.cur, self.cur_at = None, 0.0

    def add(self, ts, stream, text):
        with self.lock:
            if self.cur and CONTINUATION.match(text) and len(self.cur[2]) < MAX_RECORD_BYTES:
                self.cur[2] += "\n" + text
                self.cur_at = time.time()
                return
            self._flush()
            self.cur, self.cur_at = [ts, stream, text], time.time()

    def flush_if_idle(self, idle=1.5):
        with self.lock:
            if self.cur and time.time() - self.cur_at >= idle:
                self._flush()

    def _flush(self):
        if not self.cur:
            return
        ts, stream, msg = self.cur
        self.cur = None
        msg = msg[:MAX_RECORD_BYTES]
        level, trace, tenant = detect_level(msg, stream), detect_trace(msg), detect_tenant(msg)
        if trace:
            if tenant:
                if TRACES.put(trace, tenant):
                    enqueue(("backfill", (trace, tenant)))
            else:
                tenant = TRACES.get(trace)
        enqueue(("log", (ts, self.service, level, tenant, trace, stream, msg)))


ASSEMBLERS = {}
FOLLOWING = {}          # container id -> thread


def load_position(service):
    try:
        con = db_connect()
        row = con.execute("SELECT sec, nanos FROM positions WHERE service=?", (service,)).fetchone()
        con.close()
        if row:
            return row[0], row[1]
    except Exception:
        pass
    return int(time.time()) - BACKFILL_SECONDS, 0


def follow(cid, service, tty):
    asm = ASSEMBLERS.setdefault(service, Assembler(service))
    pos = load_position(service)
    last_saved, caught_up = 0, False
    while not STOP.is_set():
        conn = docker_conn(None)
        try:
            conn.request("GET", "/containers/%s/logs?follow=1&stdout=1&stderr=1&timestamps=1&since=%d.%09d"
                         % (cid, pos[0], pos[1]))
            resp = conn.getresponse()
            if resp.status != 200:
                resp.read()
                raise RuntimeError("status %s" % resp.status)
            partial = {"stdout": b"", "stderr": b""}
            for stream, data in log_frames(resp, tty):
                buf = partial[stream] + data
                *lines, partial[stream] = buf.split(b"\n")
                for raw in lines:
                    line = ANSI.sub("", raw.decode("utf-8", "replace")).rstrip("\r")
                    stamp, _, text = line.partition(" ")
                    p = parse_docker_ts(stamp)
                    if p is None:
                        p, text = pos, line
                    elif p < pos or (p == pos and not caught_up):
                        continue                         # already stored before a reconnect
                    pos, caught_up = p, True
                    if text.strip():
                        asm.add(p[0] + p[1] / 1e9, stream, text)
                if time.time() - last_saved > 5:
                    last_saved = time.time()
                    enqueue(("pos", (service, pos[0], pos[1])))
        except Exception as exc:
            if not STOP.is_set():
                log("log stream %s: %r" % (service, exc))
        finally:
            conn.close()
        enqueue(("pos", (service, pos[0], pos[1])))
        # stream ended: the container stopped or Docker restarted.  Leave; the
        # status loop starts a new follower when the container runs again.
        break
    FOLLOWING.pop(cid, None)


def flusher_loop():
    while not STOP.wait(1):
        for asm in list(ASSEMBLERS.values()):
            asm.flush_if_idle()


# ----------------------------------------------------------------------------
# service status
# ----------------------------------------------------------------------------
STATE = {"services": {}, "updated": 0, "error": ""}
STATE_LOCK = threading.Lock()
_CPU_PREV = {}


def _started_epoch(text):
    p = parse_docker_ts(text or "")
    return p[0] if p and p[0] > 0 else None


def classify(state, health):
    if state == "running":
        if health == "unhealthy":
            return "degraded"
        if health == "starting":
            return "starting"
        return "up"
    if state == "restarting":
        return "degraded"
    return "down"


def sample_stats(cid, entry):
    try:
        st = docker_get("/containers/%s/stats?stream=false&one-shot=true" % cid, timeout=8)
        cpu = st.get("cpu_stats", {})
        total = cpu.get("cpu_usage", {}).get("total_usage", 0)
        system = cpu.get("system_cpu_usage", 0)
        ncpu = cpu.get("online_cpus") or len(cpu.get("cpu_usage", {}).get("percpu_usage") or []) or 1
        prev = _CPU_PREV.get(cid)
        _CPU_PREV[cid] = (total, system)
        if prev and system > prev[1]:
            entry["cpu_percent"] = max(0.0, round((total - prev[0]) / (system - prev[1]) * ncpu * 100, 1))
        mem = st.get("memory_stats", {})
        usage = mem.get("usage", 0) - (mem.get("stats", {}).get("inactive_file", 0) or 0)
        entry["mem_bytes"] = max(usage, 0)
        entry["mem_limit"] = mem.get("limit", 0)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# server usage (CPU, memory, disk, swap, load) and per-service history
# ----------------------------------------------------------------------------
PROC = env("INSIGHTS_PROC", "/proc")                       # the server's /proc is visible inside a container
DISK_PATH = env("INSIGHTS_DISK_PATH") or DATA_DIR          # the filesystem this path is on is the one reported
HOST = {}                                                  # latest reading, shown on the Containers tab
_HOST_CPU_PREV = []


def _proc(name):
    with open(os.path.join(PROC, name)) as fh:
        return fh.read()


def _disk_percent():
    try:
        st = os.statvfs(DISK_PATH)
        total = st.f_blocks * st.f_frsize
        return (round((1 - st.f_bavail / st.f_blocks) * 100, 1), total) if st.f_blocks else (None, 0)
    except OSError:
        return None, 0


def host_from_proc():
    """CPU, memory, swap, load and uptime of the machine this process runs on."""
    out = {}
    try:
        fields = [float(x) for x in _proc("stat").splitlines()[0].split()[1:9]]
        idle, total = fields[3] + fields[4], sum(fields)
        if _HOST_CPU_PREV and total > _HOST_CPU_PREV[1]:
            out["cpu"] = round(max(0.0, 1 - (idle - _HOST_CPU_PREV[0]) / (total - _HOST_CPU_PREV[1])) * 100, 1)
        _HOST_CPU_PREV[:] = [idle, total]
    except Exception:
        pass
    try:
        info = {}
        for line in _proc("meminfo").splitlines():
            key, _, rest = line.partition(":")
            info[key] = float(rest.split()[0]) * 1024
        if info.get("MemTotal"):
            out["mem"] = round((1 - info.get("MemAvailable", info.get("MemFree", 0)) / info["MemTotal"]) * 100, 1)
            out["mem_total"] = int(info["MemTotal"])
        if info.get("SwapTotal"):
            out["swap"] = round((1 - info.get("SwapFree", 0) / info["SwapTotal"]) * 100, 1)
    except Exception:
        pass
    try:
        out["load1"] = float(_proc("loadavg").split()[0])
        out["uptime"] = int(float(_proc("uptime").split()[0]))
        out["cores"] = sum(1 for line in _proc("stat").splitlines() if re.match(r"^cpu\d", line))
    except Exception:
        pass
    return out


def host_from_k8s():
    """Cluster-wide CPU and memory from metrics-server; node readiness from the API.  {} when not permitted."""
    try:
        nodes = k8s_get("/api/v1/nodes", timeout=8).get("items", [])
    except Exception:
        return {}
    cap_cpu = cap_mem = 0.0
    listed = []
    for node in nodes:
        capacity = node.get("status", {}).get("allocatable") or node.get("status", {}).get("capacity") or {}
        cap_cpu += k8s_quantity(capacity.get("cpu"), "cpu")
        cap_mem += k8s_quantity(capacity.get("memory"), "mem")
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in node.get("status", {}).get("conditions", []))
        listed.append({"name": node["metadata"]["name"], "ready": ready})
    out = {"nodes": len(listed), "nodes_ready": sum(n["ready"] for n in listed), "mem_total": int(cap_mem), "cores": round(cap_cpu, 1)}
    try:
        usage = k8s_get("/apis/metrics.k8s.io/v1beta1/nodes", timeout=8).get("items", [])
        if cap_cpu and cap_mem and usage:
            out["cpu"] = round(sum(k8s_quantity(u.get("usage", {}).get("cpu"), "cpu") for u in usage) / cap_cpu * 100, 1)
            out["mem"] = round(sum(k8s_quantity(u.get("usage", {}).get("memory"), "mem") for u in usage) / cap_mem * 100, 1)
    except Exception:
        pass
    return out


def record_metrics(services):
    """Called every 30 s: stores one usage point per service and one for the server."""
    now = int(time.time())
    rows = [(now, name, s.get("cpu_percent"), s.get("mem_bytes"), s.get("restarts", 0))
            for name, s in services.items() if s.get("status") != "missing"]
    if rows:
        enqueue(("metrics", rows))
    host = host_from_k8s() if PLATFORM == "kubernetes" else host_from_proc()
    disk, disk_total = _disk_percent()
    host.update(disk=disk, disk_total=disk_total, platform=PLATFORM)
    HOST.clear()
    HOST.update(host)
    enqueue(("host", (now, host.get("cpu"), host.get("mem"), disk, host.get("swap"), host.get("load1"))))


def status_loop():
    last_uptime, last_stats = 0, 0
    while not STOP.is_set():
        try:
            listing = docker_get("/containers/json?all=1")
            services, do_stats = {}, time.time() - last_stats >= 30
            for c in listing:
                name = (c.get("Names") or ["/?"])[0].lstrip("/")
                nets = list((c.get("NetworkSettings") or {}).get("Networks") or {})
                cid = c["Id"]
                if name == SELF_NAME or (len(SELF_ID) >= 12 and cid.startswith(SELF_ID)):
                    continue                              # Insights itself
                if NETWORK and NETWORK not in nets and name not in EXPECTED:
                    continue
                try:
                    ins = docker_get("/containers/%s/json" % cid)
                except Exception:
                    continue
                st = ins.get("State", {})
                health = (st.get("Health") or {}).get("Status", "")
                entry = {
                    "name": name, "image": c.get("Image", ""), "state": st.get("Status", ""), "health": health,
                    "status": classify(st.get("Status", ""), health),
                    "started": _started_epoch(st.get("StartedAt")), "restarts": ins.get("RestartCount", 0),
                    "exit_code": st.get("ExitCode"), "oom_killed": bool(st.get("OOMKilled")),
                }
                old = STATE["services"].get(name, {})
                for k in ("cpu_percent", "mem_bytes", "mem_limit"):
                    if k in old:
                        entry[k] = old[k]
                if st.get("Status") == "running":
                    if do_stats:
                        sample_stats(cid, entry)
                    if cid not in FOLLOWING:
                        t = threading.Thread(target=follow, args=(cid, name, bool(ins.get("Config", {}).get("Tty"))),
                                             daemon=True, name="follow-" + name)
                        FOLLOWING[cid] = t
                        t.start()
                else:
                    for k in ("cpu_percent", "mem_bytes"):
                        entry.pop(k, None)
                services[name] = entry
            for name in EXPECTED:
                if name not in services:
                    services[name] = {"name": name, "status": "missing", "state": "not found", "health": "",
                                      "image": "", "started": None, "restarts": 0}
            if do_stats:
                last_stats = time.time()
                record_metrics(services)
            with STATE_LOCK:
                STATE.update(services=services, updated=time.time(), error="")
            if time.time() - last_uptime >= 60:
                last_uptime = time.time()
                now = int(time.time())
                enqueue(("uptime", [(now, n, 1 if s["status"] in ("up", "starting") else 0) for n, s in services.items()]))
        except Exception as exc:
            with STATE_LOCK:
                STATE["error"] = "Cannot read Docker: %s" % exc
            log("status error: %r" % (exc,))
        STOP.wait(POLL_SECONDS)


# ----------------------------------------------------------------------------
# Kubernetes (read only: list pods, read pod logs, read pod metrics)
# ----------------------------------------------------------------------------
K8S_POD_SUFFIX = re.compile(r"-(?:[a-z0-9]{6,10}-[a-z0-9]{5}|[a-z0-9]{5}|\d+)$")
K8S_BAD_REASONS = {"CrashLoopBackOff", "Error", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError",
                   "RunContainerError", "InvalidImageName"}


def k8s_request(path, timeout):
    """-> (connection, response).  The service-account token is read each time because it rotates."""
    target = urllib.parse.urlsplit(K8S_API)
    headers = {"Accept": "application/json"}
    try:
        with open(env("INSIGHTS_K8S_TOKEN_FILE", K8S_SA + "/token")) as fh:
            headers["Authorization"] = "Bearer " + fh.read().strip()
    except OSError:
        pass
    if target.scheme == "http":
        conn = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=timeout)
    else:
        ca = env("INSIGHTS_K8S_CA_FILE", K8S_SA + "/ca.crt")
        ctx = ssl.create_default_context(cafile=ca if os.path.exists(ca) else None)
        conn = http.client.HTTPSConnection(target.hostname, target.port or 443, timeout=timeout, context=ctx)
    conn.request("GET", path, headers=headers)
    return conn, conn.getresponse()


def k8s_get(path, timeout=15):
    conn, resp = k8s_request(path, timeout)
    try:
        body = resp.read()
        if resp.status != 200:
            raise RuntimeError("kubernetes %s -> %s %s" % (path.split("?")[0], resp.status, body[:160]))
        return json.loads(body)
    finally:
        conn.close()


def k8s_service_name(pod):
    """The workload a pod belongs to: its app label, else the pod name without the generated suffix."""
    labels = pod["metadata"].get("labels") or {}
    for key in K8S_APP_LABELS:
        if labels.get(key):
            return labels[key]
    return K8S_POD_SUFFIX.sub("", pod["metadata"]["name"])


def k8s_quantity(text, kind):
    """'250m' / '1234567n' -> cores,  '512Mi' / '1024Ki' -> bytes."""
    m = re.match(r"^([0-9.]+)([A-Za-z]*)$", str(text or "0"))
    if not m:
        return 0.0
    value, unit = float(m.group(1)), m.group(2)
    if kind == "cpu":
        return value * {"n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1}.get(unit, 1)
    return value * {"Ki": 1024, "Mi": 1024 ** 2, "Gi": 1024 ** 3, "Ti": 1024 ** 4,
                    "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "": 1}.get(unit, 1)


def k8s_follow(namespace, pod, container, service, key):
    """Streams one container's log.  Each pod container has its own position and line assembler."""
    asm = ASSEMBLERS.setdefault(key, Assembler(service))
    pos = load_position(key)
    last_saved, conn, caught_up = 0, None, False
    try:
        since = datetime.fromtimestamp(pos[0], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn, resp = k8s_request("/api/v1/namespaces/%s/pods/%s/log?container=%s&follow=true&timestamps=true&sinceTime=%s" % (
            namespace, pod, urllib.parse.quote(container), urllib.parse.quote(since)), None)
        if resp.status != 200:
            raise RuntimeError("status %s %s" % (resp.status, resp.read()[:120]))
        partial = b""
        while not STOP.is_set():
            chunk = resp.read1(65536)
            if not chunk:
                break
            *lines, partial = (partial + chunk).split(b"\n")
            for raw in lines:
                line = ANSI.sub("", raw.decode("utf-8", "replace")).rstrip("\r")
                stamp, _, text = line.partition(" ")
                p = parse_docker_ts(stamp)
                if p is None:
                    p, text = pos, line
                elif p < pos or (p == pos and not caught_up):
                    continue                             # already stored before a reconnect
                pos, caught_up = p, True
                if text.strip():
                    asm.add(p[0] + p[1] / 1e9, "stdout", text)
            if time.time() - last_saved > 5:
                last_saved = time.time()
                enqueue(("pos", (key, pos[0], pos[1])))
    except Exception as exc:
        if not STOP.is_set():
            log("log stream %s: %r" % (key, exc))
    finally:
        if conn:
            conn.close()
    asm.flush_if_idle(0)
    enqueue(("pos", (key, pos[0], pos[1])))
    ASSEMBLERS.pop(key, None)
    FOLLOWING.pop(key, None)          # the status loop starts a new follower while the pod is running


def k8s_metrics():
    """pod name -> (cores, bytes) from metrics-server; empty when it is not installed or not permitted."""
    usage = {}
    for namespace in K8S_NAMESPACES:
        try:
            data = k8s_get("/apis/metrics.k8s.io/v1beta1/namespaces/%s/pods" % namespace, timeout=8)
        except Exception:
            continue
        for item in data.get("items", []):
            cpu = sum(k8s_quantity(c.get("usage", {}).get("cpu"), "cpu") for c in item.get("containers", []))
            mem = sum(k8s_quantity(c.get("usage", {}).get("memory"), "mem") for c in item.get("containers", []))
            usage[item["metadata"]["name"]] = (cpu, mem)
    return usage


def k8s_status_loop():
    last_uptime, last_stats, usage = 0, 0, {}
    self_pod = env("HOSTNAME")
    selector = ("?labelSelector=" + urllib.parse.quote(K8S_SELECTOR)) if K8S_SELECTOR else ""
    while not STOP.is_set():
        try:
            sampled = time.time() - last_stats >= 30
            if sampled:
                last_stats, usage = time.time(), k8s_metrics()
            groups = {}
            for namespace in K8S_NAMESPACES:
                for pod in k8s_get("/api/v1/namespaces/%s/pods%s" % (namespace, selector)).get("items", []):
                    name, status = pod["metadata"]["name"], pod.get("status", {})
                    phase, service = status.get("phase", ""), k8s_service_name(pod)
                    if name == self_pod or service == SELF_NAME or phase == "Succeeded":
                        continue
                    if pod["metadata"].get("deletionTimestamp"):
                        continue                              # being replaced
                    containers = status.get("containerStatuses") or []
                    reasons = [c.get("state", {}).get("waiting", {}).get("reason", "") for c in containers]
                    started = [_started_epoch(c.get("state", {}).get("running", {}).get("startedAt")) for c in containers]
                    groups.setdefault(service, []).append({
                        "pod": name, "phase": phase,
                        "ready": phase == "Running" and bool(containers) and all(c.get("ready") for c in containers),
                        "restarts": sum(c.get("restartCount", 0) for c in containers),
                        "bad": phase == "Failed" or any(r in K8S_BAD_REASONS for r in reasons),
                        "reason": next((r for r in reasons if r), ""),
                        "oom": any(c.get("lastState", {}).get("terminated", {}).get("reason") == "OOMKilled" for c in containers),
                        "started": max([t for t in started if t] or [0]) or _started_epoch(status.get("startTime")),
                        "image": (pod.get("spec", {}).get("containers") or [{}])[0].get("image", ""),
                    })
                    if phase == "Running":
                        for c in pod.get("spec", {}).get("containers", []):
                            key = "%s/%s/%s" % (namespace, name, c["name"])
                            if key not in FOLLOWING:
                                t = threading.Thread(target=k8s_follow, args=(namespace, name, c["name"], service, key),
                                                     daemon=True, name="follow-" + key)
                                FOLLOWING[key] = t
                                t.start()
            services = {}
            for service, pods in groups.items():
                ready, total = sum(p["ready"] for p in pods), len(pods)
                if ready == total:
                    state = "up"
                elif ready:
                    state = "degraded"
                elif any(p["bad"] for p in pods):
                    state = "down"
                else:
                    state = "starting"
                reason = next((p["reason"] for p in pods if p["reason"]), "")
                entry = {
                    "name": service, "image": pods[0]["image"], "status": state,
                    "state": "%d/%d ready%s" % (ready, total, (" (%s)" % reason) if reason else ""),
                    "health": "unhealthy" if state == "degraded" else "",
                    "started": max([p["started"] for p in pods if p["started"]] or [0]) or None,
                    "restarts": sum(p["restarts"] for p in pods), "exit_code": None,
                    "oom_killed": any(p["oom"] for p in pods), "replicas": total, "replicas_ready": ready,
                }
                seen = [usage[p["pod"]] for p in pods if p["pod"] in usage]
                if seen:
                    entry["cpu_percent"] = round(sum(u[0] for u in seen) * 100, 1)      # 100 = one full core
                    entry["mem_bytes"] = int(sum(u[1] for u in seen))
                services[service] = entry
            for name in EXPECTED:
                if name not in services:
                    services[name] = {"name": name, "status": "missing", "state": "not found", "health": "",
                                      "image": "", "started": None, "restarts": 0}
            if sampled:
                record_metrics(services)
            with STATE_LOCK:
                STATE.update(services=services, updated=time.time(), error="")
            if time.time() - last_uptime >= 60:
                last_uptime = time.time()
                now = int(time.time())
                enqueue(("uptime", [(now, n, 1 if s["status"] in ("up", "starting") else 0) for n, s in services.items()]))
        except Exception as exc:
            with STATE_LOCK:
                STATE["error"] = "Cannot read Kubernetes: %s" % exc
            log("status error: %r" % (exc,))
        STOP.wait(POLL_SECONDS)


# ----------------------------------------------------------------------------
# accounts and sessions
# ----------------------------------------------------------------------------
ACCOUNTS = {}           # username -> (password, role, tenant)
SESSIONS = {}           # token -> dict
FAILS = {}              # ip -> [count, locked_until]
AUTH_LOCK = threading.Lock()


def load_accounts():
    if len(ADMIN_PASSWORD) < 10:
        log("INSIGHTS_PASSWORD is missing or shorter than 10 characters - refusing to start")
        sys.exit(2)
    ACCOUNTS[ADMIN_USER] = (ADMIN_PASSWORD, "admin", "")
    for item in [x for x in TENANT_USERS_RAW.split(";") if x.strip()]:
        parts = item.strip().split(":")
        if len(parts) != 3 or len(parts[1]) < 10 or not norm_tenant(parts[2]) or parts[0] == ADMIN_USER:
            log("ignored a malformed INSIGHTS_TENANT_USERS entry (need user:password:tenant, password >= 10 chars)")
            continue
        ACCOUNTS[parts[0]] = (parts[1], "tenant", norm_tenant(parts[2]))


def check_login(ip, username, password):
    now = time.time()
    with AUTH_LOCK:
        count, until = FAILS.get(ip, [0, 0])
        if until > now:
            return None, "Too many failed attempts. Try again in a few minutes."
    acct = ACCOUNTS.get(username)
    supplied = hashlib.sha256(password.encode()).digest()
    expected = hashlib.sha256((acct[0] if acct else secrets.token_hex(8)).encode()).digest()
    if acct and hmac.compare_digest(supplied, expected):
        token = secrets.token_urlsafe(32)
        with AUTH_LOCK:
            FAILS.pop(ip, None)
            for k in [k for k, s in SESSIONS.items() if s["exp"] < now]:
                SESSIONS.pop(k, None)
            SESSIONS[token] = {"user": username, "role": acct[1], "tenant": acct[2], "exp": now + SESSION_HOURS * 3600}
        log("login ok user=%s ip=%s" % (username, ip))
        return token, ""
    with AUTH_LOCK:
        count += 1
        FAILS[ip] = [0, now + 300] if count >= 5 else [count, 0]
    log("login FAILED user=%r ip=%s" % (username[:40], ip))
    return None, "Wrong username or password."


# ----------------------------------------------------------------------------
# portal single sign-on (Keycloak)
# ----------------------------------------------------------------------------
TOKEN_CACHE = {}        # sha256(token) -> (expires, result)


def _b64json(part):
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def keycloak_userinfo(realm, token):
    """Ask Keycloak whether this token is genuine and still valid.  Returns the userinfo dict or None."""
    path = "/realms/%s/protocol/openid-connect/userinfo" % urllib.parse.quote(realm, safe="")
    target = urllib.parse.urlsplit(AUTH_CONNECT or "https://%s:%d" % (AUTH_HOST, AUTH_PORT))
    host, port = target.hostname, target.port or (443 if target.scheme == "https" else 80)
    if target.scheme == "http":
        conn = http.client.HTTPConnection(host, port, timeout=8)
    else:
        ctx = ssl.create_default_context(cafile=SSO_CA_FILE or None)
        if not SSO_TLS_VERIFY:
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        conn = http.client.HTTPSConnection(AUTH_HOST, port, timeout=8, context=ctx)
        # connect to the given address but check the certificate against the public Keycloak name
        conn.sock = ctx.wrap_socket(socket.create_connection((host, port), timeout=8), server_hostname=AUTH_HOST)
    try:
        conn.request("GET", path, headers={"Authorization": "Bearer " + token, "Host": "%s:%d" % (AUTH_HOST, AUTH_PORT),
                                           "Accept": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        return json.loads(body) if resp.status == 200 else None
    finally:
        conn.close()


def verify_portal_token(token):
    """-> (session fields, '') or (None, reason).  The tenant comes from the verified issuer only."""
    if not SSO_ENABLED or not AUTH_HOST:
        return None, "Portal sign-in is not configured (AUTH_SERVER_URL)."
    key = hashlib.sha256(token.encode()).hexdigest()
    hit = TOKEN_CACHE.get(key)
    if hit and hit[0] > time.time():
        return hit[1], ""
    try:
        parts = token.split(".")
        claims = _b64json(parts[1]) if len(parts) == 3 else {}
        iss = urllib.parse.urlsplit(str(claims.get("iss", "")))
        realm = iss.path[len("/realms/"):] if iss.path.startswith("/realms/") else ""
    except Exception:
        return None, "Unreadable token."
    if iss.scheme != "https" or (iss.hostname or "").lower() != AUTH_HOST or not SAFE.match(realm):
        return None, "Token was not issued by this installation."
    if float(claims.get("exp", 0)) < time.time():
        return None, "Token has expired."
    try:
        info = keycloak_userinfo(realm, token)
    except Exception as exc:
        log("sso: cannot reach Keycloak: %r" % (exc,))
        return None, "Cannot reach the authentication server."
    if info is None:
        return None, "Token was rejected by the authentication server."
    roles = set(claims.get("realm_access", {}).get("roles", []) or [])
    for client in (claims.get("resource_access") or {}).values():
        roles.update(client.get("roles", []) or [])
    roles.update(str(g).strip("/") for g in (claims.get("groups") or []))
    user = str(info.get("preferred_username") or claims.get("preferred_username") or info.get("sub") or "portal-user")[:80]
    if realm.lower() in ADMIN_REALMS:
        result = {"user": user, "role": "admin", "tenant": ""}
    else:
        tenant = norm_tenant(realm)
        if not tenant:
            return None, "This realm is not a tenant."
        if SSO_ROLE and SSO_ROLE not in roles:
            log("sso: user=%s realm=%s lacks role %s; roles in the token: %s" % (
                user, realm, SSO_ROLE, ", ".join(sorted(roles))[:600] or "(none)"))
            return None, "Your portal role does not include access to Insights."
        result = {"user": user, "role": "tenant", "tenant": tenant}
    if len(TOKEN_CACHE) > 5000:
        TOKEN_CACHE.clear()
    TOKEN_CACHE[key] = (min(time.time() + 60, float(claims.get("exp", 0))), result)
    return result, ""


# ----------------------------------------------------------------------------
# queries
# ----------------------------------------------------------------------------
def parse_time(value, default):
    if not value:
        return default
    m = RELATIVE.match(value)
    if m:
        return time.time() - int(m.group(1)) * UNIT[m.group(2)]
    try:
        return float(value)
    except ValueError:
        return default


def log_filter(q, session):
    """Builds the WHERE clause.  A tenant account is pinned to its tenant here."""
    now = time.time()
    t_from, t_to = parse_time(q.get("from"), now - 3600), parse_time(q.get("to"), now + 60)
    where, args = ["ts >= ?", "ts <= ?"], [t_from, t_to]
    tenant = session["tenant"] if session["role"] == "tenant" else q.get("tenant", "")
    if session["role"] == "tenant" and SHARED_SERVICES:
        where.append("(tenant = ? OR (tenant = '' AND service IN (%s)))" % ",".join("?" * len(SHARED_SERVICES)))
        args += [norm_tenant(tenant) or "\x00"] + SHARED_SERVICES
    elif tenant == "-":
        where.append("tenant = ''")
    elif tenant:
        where.append("tenant = ?")
        args.append(norm_tenant(tenant) or "\x00")
    services = [s for s in q.get("service", "").split(",") if SAFE.match(s)]
    if services:
        where.append("service IN (%s)" % ",".join("?" * len(services)))
        args += services
    levels = [l for l in q.get("level", "").upper().split(",") if l in LEVELS]
    if levels:
        where.append("level IN (%s)" % ",".join("?" * len(levels)))
        args += levels
    trace = q.get("trace", "")
    if re.match(r"^[0-9a-f-]{16,36}$", trace):
        where.append("trace = ?")
        args.append(trace)
    text = q.get("q", "")[:200]
    if text:
        where.append("msg LIKE ? ESCAPE '\\'")
        args.append("%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    return where, args, t_from, t_to


def q_logs(q, session):
    where, args, _, _ = log_filter(q, session)
    limit = max(1, min(int(q.get("limit", "300") or 300), 200000 if q.get("format") == "text" else 5000))
    first_page = not q.get("after") and not (q.get("before_ts") and q.get("before_id"))
    count_where, count_args = " AND ".join(where), list(args)
    order = "ts DESC, id DESC"
    if q.get("after"):
        where.append("id > ?")
        args.append(int(q["after"]))
        order = "id ASC"
    elif q.get("before_ts") and q.get("before_id"):
        where.append("(ts < ? OR (ts = ? AND id < ?))")
        args += [float(q["before_ts"]), float(q["before_ts"]), int(q["before_id"])]
    con = db_connect()
    try:
        rows = con.execute("SELECT id,ts,service,level,tenant,trace,stream,msg FROM logs WHERE %s ORDER BY %s LIMIT ?"
                           % (" AND ".join(where), order), args + [limit]).fetchall()
        top = con.execute("SELECT coalesce(max(id),0) FROM logs").fetchone()[0]
        total = con.execute("SELECT count(*) FROM logs WHERE " + count_where, count_args).fetchone()[0] if first_page else None
    finally:
        con.close()
    keys = ("id", "ts", "service", "level", "tenant", "trace", "stream", "msg")
    return {"lines": [dict(zip(keys, r)) for r in rows], "max_id": top, "limit": limit, "total": total}


def q_overview(q, session):
    """Panels above the log stream: lines / errors / warnings per minute (last 5 minutes), errors per
    service and the latest errors in the chosen period.  Same tenant restriction as the log list."""
    base = {k: v for k, v in q.items() if k not in ("level", "after", "before_ts", "before_id")}
    where, args, _, _ = log_filter(base, session)
    recent = dict(base, **{"from": "5m"})
    recent.pop("to", None)
    w5, a5, _, _ = log_filter(recent, session)
    errors = " AND level IN ('ERROR','FATAL')"
    con = db_connect()
    try:
        levels = dict(con.execute("SELECT level, count(*) FROM logs WHERE %s GROUP BY level" % " AND ".join(w5), a5).fetchall())
        by_service = con.execute("SELECT service, count(*) n FROM logs WHERE %s%s GROUP BY service ORDER BY n DESC LIMIT 12"
                                 % (" AND ".join(where), errors), args).fetchall()
        total = con.execute("SELECT count(*) FROM logs WHERE %s%s" % (" AND ".join(where), errors), args).fetchone()[0]
        rows = con.execute("SELECT id,ts,service,level,tenant,trace,stream,msg FROM logs WHERE %s%s ORDER BY ts DESC, id DESC LIMIT 30"
                           % (" AND ".join(where), errors), args).fetchall()
    finally:
        con.close()
    keys = ("id", "ts", "service", "level", "tenant", "trace", "stream", "msg")
    return {
        "per_minute": {"lines": round(sum(levels.values()) / 5, 1),
                       "errors": round((levels.get("ERROR", 0) + levels.get("FATAL", 0)) / 5, 1),
                       "warnings": round(levels.get("WARN", 0) / 5, 1)},
        "errors_total": total,
        "errors_by_service": [{"service": s, "errors": n} for s, n in by_service],
        "recent_errors": [dict(zip(keys, r)) for r in rows],
    }


def q_histogram(q, session):
    where, args, t_from, t_to = log_filter(q, session)
    t_to = min(t_to, time.time())
    buckets = 60
    width = max((t_to - t_from) / buckets, 1)
    con = db_connect()
    try:
        rows = con.execute("SELECT CAST((ts - ?) / ? AS INTEGER) b, level, count(*) FROM logs WHERE %s GROUP BY b, level"
                           % " AND ".join(where), [t_from, width] + args).fetchall()
    finally:
        con.close()
    out = [{"t": t_from + i * width, "error": 0, "warn": 0, "other": 0} for i in range(buckets)]
    for b, level, n in rows:
        if 0 <= b < buckets:
            out[b]["error" if level in ("ERROR", "FATAL") else "warn" if level == "WARN" else "other"] += n
    return {"buckets": out, "width": width}


def q_tenants(q, session):
    since = parse_time(q.get("from"), time.time() - 86400)
    where, args = "ts >= ?", [since]
    if session["role"] == "tenant":
        where, args = where + " AND tenant = ?", args + [session["tenant"]]
    con = db_connect()
    try:
        rows = con.execute("SELECT tenant, service, count(*), sum(level IN ('ERROR','FATAL')), sum(level='WARN'), max(ts) "
                           "FROM logs WHERE %s GROUP BY tenant, service" % where, args).fetchall()
    finally:
        con.close()
    tenants = {}
    for tenant, service, n, err, warn, last in rows:
        t = tenants.setdefault(tenant, {"tenant": tenant, "lines": 0, "errors": 0, "warnings": 0, "last": 0, "services": {}})
        t["lines"] += n
        t["errors"] += err or 0
        t["warnings"] += warn or 0
        t["last"] = max(t["last"], last or 0)
        t["services"][service] = {"lines": n, "errors": err or 0}
    if session["role"] != "tenant":
        for name in KNOWN_TENANTS:
            tenants.setdefault(name, {"tenant": name, "lines": 0, "errors": 0, "warnings": 0, "last": 0, "services": {}})
    return {"tenants": sorted(tenants.values(), key=lambda t: (t["tenant"] == "", -t["lines"], t["tenant"])), "since": since}


def q_services(session):
    with STATE_LOCK:
        services = [dict(s) for s in STATE["services"].values()]
        updated, error = STATE["updated"], STATE["error"]
    now = int(time.time())
    start, width, n = now - 86400, 1800, 48
    con = db_connect()
    try:
        avail = con.execute("SELECT service, (ts - ?) / ? b, sum(up), count(*) FROM uptime WHERE ts >= ? GROUP BY service, b",
                            (start, width, start)).fetchall()
        errs = dict(con.execute("SELECT service, count(*) FROM logs WHERE ts >= ? AND level IN ('ERROR','FATAL') GROUP BY service",
                                (now - 3600,)).fetchall()) if session["role"] == "admin" else {}
    finally:
        con.close()
    strips = {}
    for service, b, up, total in avail:
        if 0 <= b < n:
            strips.setdefault(service, [None] * n)[b] = round(up / total, 3)
    order = {name: i for i, name in enumerate(EXPECTED)}
    for s in services:
        strip = strips.get(s["name"], [None] * n)
        seen = [x for x in strip if x is not None]
        s["availability"] = strip
        s["availability_24h"] = round(sum(seen) / len(seen) * 100, 2) if seen else None
        s["errors_1h"] = errs.get(s["name"], 0)
    services.sort(key=lambda s: (order.get(s["name"], 999), s["name"]))
    return {"services": services, "updated": updated, "error": error, "now": time.time(),
            "dropped_records": DROPPED[0]}


def split_image(ref):
    """'registry:5000/team/app:1.2@sha256:..' -> ('registry:5000/team/app', '1.2')."""
    ref = (ref or "").split("@")[0]
    for prefix in ("docker-pullable://", "docker://", "containerd://"):
        if ref.startswith(prefix):
            ref = ref[len(prefix):]
    head, sep, tail = ref.rpartition(":")
    if sep and "/" not in tail:
        return head, tail
    return ref, ""


def q_images(session):
    """Images tab: every image with its tag, digest and the containers that use it."""
    rows = []
    if PLATFORM == "kubernetes":
        seen = {}
        for namespace in K8S_NAMESPACES:
            for pod in k8s_get("/api/v1/namespaces/%s/pods" % namespace).get("items", []):
                service = k8s_service_name(pod)
                statuses = (pod.get("status", {}).get("containerStatuses") or []) + (pod.get("status", {}).get("initContainerStatuses") or [])
                for c in statuses:
                    repo, tag = split_image(c.get("image"))
                    digest = c.get("imageID", "").rpartition("@")[2] if "@" in c.get("imageID", "") else ""
                    row = seen.setdefault((repo, tag, digest), {
                        "repository": repo, "tag": tag or "latest", "digest": digest, "id": "", "size": None,
                        "created": None, "used_by": set()})
                    row["used_by"].add(service)
        rows = list(seen.values())
        # Sizes come from the nodes' image lists, when the node-reader ClusterRole is in place.
        sizes = {}
        try:
            for node in k8s_get("/api/v1/nodes", timeout=8).get("items", []):
                for image in node.get("status", {}).get("images") or []:
                    for name in image.get("names") or []:
                        sizes[name] = image.get("sizeBytes")
        except Exception:
            pass
        for row in rows:
            for name in ("%s@%s" % (row["repository"], row["digest"]), "%s:%s" % (row["repository"], row["tag"])):
                if sizes.get(name):
                    row["size"] = sizes[name]
                    break
    else:
        users = {}
        for c in docker_get("/containers/json?all=1"):
            users.setdefault(c.get("ImageID", ""), set()).add((c.get("Names") or ["/?"])[0].lstrip("/"))
        for image in docker_get("/images/json"):
            digests = {}
            for ref in image.get("RepoDigests") or []:
                repo, _, digest = ref.partition("@")
                digests[repo] = digest
            any_digest = next(iter(digests.values()), "")
            for ref in (image.get("RepoTags") or ["<none>:<none>"]):
                repo, tag = split_image(ref)
                rows.append({
                    "repository": repo, "tag": tag or "<none>", "digest": digests.get(repo, any_digest),
                    "id": image.get("Id", "").replace("sha256:", "")[:12], "size": image.get("Size"),
                    "created": image.get("Created"), "used_by": set(users.get(image.get("Id", ""), ()))})
    for row in rows:
        row["used_by"] = sorted(row["used_by"])
    rows.sort(key=lambda r: (not r["used_by"], r["repository"].lower(), r["tag"]))
    return {"platform": PLATFORM, "images": rows, "in_use": sum(1 for r in rows if r["used_by"]), "now": time.time()}


def q_containers(q, session):
    """Containers tab: server usage now, and CPU / memory per service over the chosen period."""
    base = q_services(session)
    now = int(time.time())
    span = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800}.get(q.get("from", "6h"), 21600)
    buckets = 36
    width = span / buckets
    start = now - span
    con = db_connect()
    try:
        series = con.execute("SELECT service, CAST((ts - ?) / ? AS INTEGER) b, avg(cpu), avg(mem) FROM metrics "
                             "WHERE ts >= ? GROUP BY service, b", (start, width, start)).fetchall()
        day = con.execute("SELECT service, min(restarts) FROM metrics WHERE ts >= ? AND restarts IS NOT NULL GROUP BY service",
                          (now - 86400,)).fetchall()
    finally:
        con.close()
    cpu, mem, first = {}, {}, dict(day)
    for service, b, c, m in series:
        if 0 <= b < buckets:
            cpu.setdefault(service, [None] * buckets)[b] = None if c is None else round(c, 1)
            mem.setdefault(service, [None] * buckets)[b] = None if m is None else int(m)
    # History shorter than the chosen period: start the strips at the first reading, so they
    # fill from the left edge instead of beginning with a block of empty cells.
    filled = [i for values in cpu.values() for i, v in enumerate(values) if v is not None]
    first_bucket = min(filled) if filled else 0
    if first_bucket:
        cpu = {k: v[first_bucket:] for k, v in cpu.items()}
        mem = {k: v[first_bucket:] for k, v in mem.items()}
        start += int(first_bucket * width)
        buckets -= first_bucket
    containers = []
    for s in base["services"]:
        name = s["name"]
        s24 = max(0, (s.get("restarts") or 0) - first[name]) if first.get(name) is not None else 0
        containers.append({
            "name": name, "status": s["status"], "state": s.get("state", ""), "health": s.get("health", ""),
            "started": s.get("started"), "restarts": s.get("restarts", 0), "restarts_24h": s24,
            "cpu_percent": s.get("cpu_percent"), "mem_bytes": s.get("mem_bytes"), "mem_limit": s.get("mem_limit"),
            "replicas": s.get("replicas"), "replicas_ready": s.get("replicas_ready"),
            "availability_24h": s.get("availability_24h"), "oom_killed": s.get("oom_killed", False),
            "cpu_series": cpu.get(name, [None] * buckets), "mem_series": mem.get(name, [None] * buckets),
        })
    return {
        "platform": PLATFORM, "now": time.time(), "updated": base["updated"], "error": base["error"],
        "from": start, "bucket_seconds": width,
        "summary": {
            "running": sum(1 for c in containers if c["status"] in ("up", "starting", "degraded")),
            "total": len(containers), "restarts_24h": sum(c["restarts_24h"] for c in containers),
            "host": dict(HOST),
        },
        "containers": containers,
    }


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "Insights"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    # -- helpers --
    def client_ip(self):
        fwd = self.headers.get("X-Real-IP") or (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return fwd or self.client_address[0]

    def send(self, code, body, ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, separators=(",", ":")).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'self'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def session(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                s = SESSIONS.get(v)
                if s and s["exp"] > time.time():
                    return s, v
        return None, None

    def host_tenant(self):
        """Tenant this portal address belongs to, or '' when the address is not tenant-bound."""
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        if not PORTAL_DOMAIN or host in ADMIN_HOSTS or not host.endswith("." + PORTAL_DOMAIN):
            return ""
        label = host[:-len(PORTAL_DOMAIN) - 1]
        return norm_tenant(label) if "." not in label else ""

    def route(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == BASE:
            return None, {}
        if path.startswith(BASE + "/"):
            path = path[len(BASE):]
        q = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
        return path, q

    def cookie(self, token, max_age):
        https = (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
        secure = https if COOKIE_SECURE == "auto" else COOKIE_SECURE not in ("false", "0", "no")
        return "%s=%s; Path=%s/; HttpOnly; SameSite=Strict; Max-Age=%d%s" % (
            COOKIE, token, BASE, max_age, "; Secure" if secure else "")

    # -- verbs --
    def do_GET(self):
        try:
            path, q = self.route()
            if path == "/healthz":
                return self.send(200, {"status": "ok"})
            if path == "/" and not self.path.startswith(BASE + "/"):
                path = None                               # http://<server>:9420/ -> the pages
            if path is None:
                return self.send(302, b"", headers={"Location": BASE + "/"}) if UI_ENABLED else self.send(404, {"error": "not found"})
            if not path.startswith("/api/"):
                return self.page(path)
            session, _ = self.session()
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer ") and len(auth) < 8000:
                # the portal's own page: every request carries the user's Keycloak token (checked, cached 60 s)
                fields, err = verify_portal_token(auth[7:].strip())
                if not fields:
                    return self.send(401, {"error": err})
                session = dict(fields, sso=True)
            if not session:
                return self.send(401, {"error": "sign in required"})
            pin = "" if session.get("sso") else self.host_tenant()
            if pin:
                if session["role"] == "tenant" and session["tenant"] != pin:
                    return self.send(403, {"error": "This account belongs to another tenant."})
                session = dict(session, role="tenant", tenant=pin)     # every query below is pinned
            if path == "/api/me":
                return self.send(200, {"user": session["user"], "role": session["role"], "tenant": session["tenant"],
                                       "pinned": bool(pin), "sso": bool(session.get("sso")), "retention_days": RETENTION_DAYS,
                                       "known_tenants": KNOWN_TENANTS if session["role"] == "admin" else []})
            if path == "/api/services":
                return self.send(200, q_services(session))
            if path == "/api/images":
                return self.send(200, q_images(session))
            if path == "/api/containers":
                return self.send(200, q_containers(q, session))
            if path == "/api/tenants":
                return self.send(200, q_tenants(q, session))
            if path == "/api/overview":
                return self.send(200, q_overview(q, session))
            if path == "/api/histogram":
                return self.send(200, q_histogram(q, session))
            if path == "/api/logs":
                data = q_logs(q, session)
                if q.get("format") == "text":
                    text = "\n".join("%s %-5s %s [%s] %s" % (
                        datetime.fromtimestamp(l["ts"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                        l["level"], l["service"], l["tenant"] or "-", l["msg"]) for l in reversed(data["lines"]))
                    return self.send(200, text + "\n", "text/plain; charset=utf-8",
                                     {"Content-Disposition": 'attachment; filename="insights-logs.txt"'})
                return self.send(200, data)
            return self.send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log("request error %s: %r" % (self.path[:80], exc))
            try:
                self.send(500, {"error": "internal error"})
            except Exception:
                pass

    def page(self, path):
        """One of the page files.  Only plain file names from the ui folder are served."""
        name = "index.html" if path in ("/", "/index.html") else os.path.basename(path)
        full = os.path.join(UI_DIR, name)
        ext = os.path.splitext(name)[1]
        if not UI_ENABLED or path.count("/") != 1 or ext not in UI_TYPES or not os.path.isfile(full):
            return self.send(404, {"error": "not found"})
        with open(full, "rb") as fh:
            self.send(200, fh.read(), UI_TYPES[ext])

    def do_POST(self):
        try:
            path, _ = self.route()
            length = min(int(self.headers.get("Content-Length") or 0), 4096)
            raw = self.rfile.read(length) if length else b""
            if path == "/api/login":
                try:
                    body = json.loads(raw or b"{}")
                    username, password = str(body.get("username", "")), str(body.get("password", ""))
                except Exception:
                    return self.send(400, {"error": "bad request"})
                pin, acct = self.host_tenant(), ACCOUNTS.get(username)
                if pin and acct and acct[1] == "tenant" and acct[2] != pin:
                    username = ""                                      # another tenant's account: treat as wrong login
                token, err = check_login(self.client_ip(), username, password)
                if not token:
                    time.sleep(0.5)
                    return self.send(401, {"error": err})
                return self.send(200, {"ok": True}, headers={"Set-Cookie": self.cookie(token, int(SESSION_HOURS * 3600))})
            if path == "/api/sso":
                auth = self.headers.get("Authorization") or ""
                if not auth.lower().startswith("bearer ") or len(auth) > 8000:
                    return self.send(400, {"error": "bad request"})
                fields, err = verify_portal_token(auth[7:].strip())
                if not fields:
                    return self.send(401, {"error": err})
                token = secrets.token_urlsafe(32)
                with AUTH_LOCK:
                    SESSIONS[token] = dict(fields, sso=True, exp=time.time() + SESSION_HOURS * 3600)
                log("sso ok user=%s tenant=%s ip=%s" % (fields["user"], fields["tenant"] or "(all)", self.client_ip()))
                return self.send(200, {"ok": True}, headers={"Set-Cookie": self.cookie(token, int(SESSION_HOURS * 3600))})
            if path == "/api/logout":
                _, token = self.session()
                SESSIONS.pop(token, None)
                return self.send(200, {"ok": True}, headers={"Set-Cookie": self.cookie("", 0)})
            return self.send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log("request error %s: %r" % (self.path[:80], exc))
            try:
                self.send(500, {"error": "internal error"})
            except Exception:
                pass


def main():
    load_accounts()
    os.makedirs(DATA_DIR, exist_ok=True)
    con = db_connect()
    con.executescript(SCHEMA)
    con.close()
    for target in (writer_loop, flusher_loop, k8s_status_loop if PLATFORM == "kubernetes" else status_loop):
        threading.Thread(target=target, daemon=True, name=target.__name__).start()
    where = ("kubernetes namespaces=%s" % ",".join(K8S_NAMESPACES)) if PLATFORM == "kubernetes" else ("docker network=%s" % (NETWORK or "(all)"))
    log("listening on :%d%s/  %s  tenants=%s  retention=%sd  accounts=%d" % (
        PORT, BASE, where, ",".join(KNOWN_TENANTS) or "(auto)", RETENTION_DAYS, len(ACCOUNTS)))
    log("portal sign-in (Keycloak): %s" % (("on, issuer https://%s, required role: %s" % (AUTH_HOST, SSO_ROLE or "(any signed-in user)"))
                                           if SSO_ENABLED and AUTH_HOST else "off (set AUTH_SERVER_URL)"))
    log("pages at %s/: %s" % (BASE, "on" if UI_ENABLED else "off (API only)"))
    log("shared services (unlabelled lines visible to every tenant): %s" % (", ".join(SHARED_SERVICES) or "(none)"))
    log("tenant isolation by address: %s" % (("on for *.%s, all-tenant view on: %s" % (PORTAL_DOMAIN, ", ".join(sorted(ADMIN_HOSTS)) or "(none)"))
                                             if PORTAL_DOMAIN else "off (set INSIGHTS_PORTAL_DOMAIN)"))
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STOP.set()


if __name__ == "__main__":
    main()
