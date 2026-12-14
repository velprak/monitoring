#!/usr/bin/env python3
"""A fake Docker Engine API on a unix socket, for testing Insights without Docker.

    python3 tests/mock_docker.py /tmp/mock-docker.sock
"""
import hashlib
import json
import os
import random
import socketserver
import sys
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

SOCK = sys.argv[1] if len(sys.argv) > 1 else "/tmp/mock-docker.sock"
START = time.time() - 7200
NAMES = ["postgres", "consul", "configserver", "authentication", "apigateway", "gateway", "biometricservice",
         "credentialservice", "directoryservice", "enrollmentservice", "keymanagement", "reportsmanagement",
         "tenantmanagement", "usermanagement", "verifiablecredentialservice", "web_ui", "nginx", "insights"]
DOWN = {"biometricservice"}
UNHEALTHY = {"keymanagement"}
TENANTS = ["tenant-a", "tenant-b", "acme"]
RECENT = []


def image_id(name):
    return "sha256:" + hashlib.sha256(name.encode()).hexdigest()


def stamp(t=None):
    d = datetime.fromtimestamp(t or time.time(), timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + "%09dZ" % (d.microsecond * 1000 + random.randint(0, 999))


def lines_for(name):
    tenant = random.choice(TENANTS)
    trace = "%032x" % random.getrandbits(128)
    span = "%016x" % random.getrandbits(64)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    if name == "nginx":
        code = random.choice([200, 200, 200, 204, 401, 502])
        return [(1, '10.0.0.7 - - [11/Nov/2026:10:00:00 +0000] "GET /realms/%s/protocol/openid-connect/certs HTTP/1.1" %d 512 "-" "okhttp"' % (tenant, code))]
    if name == "postgres":
        return [(2, "%s UTC [71] LOG:  checkpoint complete: wrote 41 buffers" % now)]
    if name == "authentication":
        return [(1, '%s WARN  [org.keycloak.events] (executor-thread-3) type="LOGIN_ERROR", realmId="6f1c", realmName="%s", clientId="web_ui", error="invalid_user_credentials"' % (now, tenant))]
    if name == "gateway":
        # only the gateway line names the tenant; downstream lines share the trace id
        RECENT.append(trace); del RECENT[:-20]
        return [(1, "%s  INFO 1 --- [gateway,%s,%s] [reactor-http-epoll-2] c.i.gateway.AccessLogFilter : POST /api/credentials tenant=%s status=200" % (now, trace, span, tenant))]
    if name == "credentialservice":
        t = random.random()
        if t < 0.25:
            return [(1, "%s ERROR 1 --- [credentialservice,%s,%s] [nio-10004-exec-7] c.i.credential.IssueService : Issuance failed for tenantId: %s" % (now, trace, span, tenant)),
                    (1, "java.lang.IllegalStateException: signing key not found"),
                    (1, "\tat com.example.credential.IssueService.issue(IssueService.java:118)"),
                    (1, "\tat com.example.credential.web.IssueResource.create(IssueResource.java:64)"),
                    (1, "Caused by: java.security.KeyStoreException: alias missing"),
                    (1, "\t... 42 more")]
        if RECENT:
            trace = random.choice(RECENT)
        return [(1, "%s DEBUG 1 --- [credentialservice,%s,%s] [nio-10004-exec-2] c.i.credential.IssueService : building credential payload" % (now, trace, span))]
    return [(1, "%s  INFO 1 --- [%s,%s,%s] [main] c.i.%s.Heartbeat : consul check passed" % (now, name, trace, span, name))]





class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def address_string(self):
        return "unix"

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self._json({"message": "mock docker: writes are not expected"}, 500)
        print("UNEXPECTED WRITE", self.path, flush=True)

    do_DELETE = do_PUT = do_POST

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/containers/json":
            return self._json([{"Id": n * 4, "Names": ["/" + n], "Image": "example/%s:1.0" % n, "ImageID": image_id(n),
                                "NetworkSettings": {"Networks": {"app_default": {}}}} for n in NAMES])
        if path == "/images/json":
            out = [{"Id": image_id(n), "RepoTags": ["registry.example.com:5000/example/%s:1.0" % n, "example/%s:latest" % n] if n == "gateway" else ["example/%s:1.0" % n],
                    "RepoDigests": [] if n == "web_ui" else ["example/%s@sha256:%s" % (n, hashlib.sha256(("d" + n).encode()).hexdigest())],
                    "Created": int(time.time()) - 86400 * (3 + len(n)), "Size": (120 + 13 * len(n)) * 1048576} for n in NAMES]
            out.append({"Id": image_id("old"), "RepoTags": ["example/gateway:0.9"], "RepoDigests": ["example/gateway@sha256:" + "ab" * 32],
                        "Created": int(time.time()) - 86400 * 90, "Size": 300 * 1048576})
            out.append({"Id": image_id("dangling"), "RepoTags": None, "RepoDigests": None, "Created": int(time.time()) - 86400 * 40, "Size": 80 * 1048576})
            return self._json(out)
        parts = path.strip("/").split("/")
        name = parts[1][:len(parts[1]) // 4] if len(parts) > 1 else ""
        if len(parts) == 3 and parts[2] == "json":
            running = name not in DOWN
            state = {"Status": "running" if running else "exited", "ExitCode": 0 if running else 137,
                     "OOMKilled": not running, "StartedAt": stamp(START)}
            if name in UNHEALTHY:
                state["Health"] = {"Status": "unhealthy"}
            elif name == "postgres":
                state["Health"] = {"Status": "healthy"}
            return self._json({"State": state, "RestartCount": 3 if name in UNHEALTHY else 0, "Config": {"Tty": False}})
        if len(parts) == 3 and parts[2] == "stats":
            return self._json({"cpu_stats": {"cpu_usage": {"total_usage": int((time.time() - START) * 1e9 * 0.35)},
                                             "system_cpu_usage": int((time.time() - START) * 4e9), "online_cpus": 4},
                               "memory_stats": {"usage": random.randint(300, 900) * 1048576, "limit": 8 * 1073741824,
                                                "stats": {"inactive_file": 50 * 1048576}}})
        if len(parts) == 3 and parts[2] == "logs":
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.docker.multiplexed-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                while True:
                    for stream, text in lines_for(name):
                        payload = (stamp() + " " + text + "\n").encode()
                        frame = bytes([stream, 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload
                        self.wfile.write(b"%x\r\n" % len(frame) + frame + b"\r\n")
                    self.wfile.flush()
                    time.sleep(random.uniform(0.3, 1.5))
            except (BrokenPipeError, ConnectionResetError):
                return
        self._json({"message": "not found"}, 404)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


if os.path.exists(SOCK):
    os.unlink(SOCK)
print("mock docker on", SOCK, flush=True)
Server(SOCK, Handler).serve_forever()
