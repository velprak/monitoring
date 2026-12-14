#!/usr/bin/env python3
"""A fake Kubernetes API (plain http) for testing Insights without a cluster.

    python3 tests/mock_k8s.py 9888
    INSIGHTS_PLATFORM=kubernetes INSIGHTS_K8S_API=http://127.0.0.1:9888 INSIGHTS_NAMESPACE=demo ... python3 app/insights.py
"""
import json, random, sys, time, urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

START = datetime.fromtimestamp(time.time() - 7200, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
TENANTS = ["tenant-a", "tenant-b"]


def pod(name, labels=None, phase="Running", ready=True, restarts=0, waiting=""):
    state = {"waiting": {"reason": waiting}} if waiting else {"running": {"startedAt": START}}
    return {"metadata": {"name": name, "labels": labels or {}},
            "spec": {"containers": [{"name": "main", "image": "example/%s:1.0" % name.split("-")[0]}]},
            "status": {"phase": phase, "startTime": START,
                       "containerStatuses": [{"name": "main", "image": "registry.example.com/example/%s:1.0" % name.split("-")[0],
                                              "imageID": "registry.example.com/example/%s@sha256:%064x" % (name.split("-")[0], abs(hash(name.split("-")[0]))),
                                              "ready": ready, "restartCount": restarts, "state": state,
                                              "lastState": {"terminated": {"reason": "OOMKilled"}} if waiting else {}}]}}


PODS = [
    pod("gateway-6c9f7d8b5c-x2k4p", {"app": "gateway"}), pod("gateway-6c9f7d8b5c-9hq7z", {"app": "gateway"}),
    pod("directoryservice-7d9f8c6b54-abcde"),                                   # no app label: name is derived
    pod("credentialservice-5b6c7d8e9f-qwert", {"app.kubernetes.io/name": "credentialservice"}, ready=False, restarts=7, waiting="CrashLoopBackOff"),
    pod("usermanagement-58d7c9b6f4-aaaaa", {"app": "usermanagement"}), pod("usermanagement-58d7c9b6f4-bbbbb", {"app": "usermanagement"}, ready=False),
    pod("postgres-0", {"app": "postgres"}),
    pod("db-migrate-28391", {"app": "db-migrate"}, phase="Succeeded"),          # finished job: ignored
    pod("insights-7f8d9c6b5d-zzzzz", {"app": "insights"}),                      # itself: ignored
]


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        print("UNEXPECTED WRITE", self.path, flush=True); self._json({"message": "read only"}, 403)
    do_PUT = do_DELETE = do_PATCH = do_POST
    def do_GET(self):
        path = self.path.split("?")[0]; parts = path.strip("/").split("/")
        if path == "/api/v1/namespaces/demo/pods":
            return self._json({"items": PODS})
        if path == "/apis/metrics.k8s.io/v1beta1/namespaces/demo/pods":
            return self._json({"items": [{"metadata": {"name": p["metadata"]["name"]},
                                          "containers": [{"usage": {"cpu": "%dm" % random.randint(20, 400), "memory": "%dMi" % random.randint(300, 900)}}]} for p in PODS]})
        if path == "/api/v1/nodes":
            return self._json({"items": [{"metadata": {"name": "node-%d" % i}, "status": {"allocatable": {"cpu": "4", "memory": "16Gi"},
                               "images": [{"names": ["registry.example.com/example/%s:1.0" % n], "sizeBytes": (200 + 17 * len(n)) * 1048576}
                                          for n in ("gateway", "postgres", "usermanagement")],
                               "conditions": [{"type": "Ready", "status": "True" if i < 2 else "False"}]}} for i in range(3)]})
        if path == "/apis/metrics.k8s.io/v1beta1/nodes":
            return self._json({"items": [{"metadata": {"name": "node-%d" % i}, "usage": {"cpu": "%dm" % random.randint(300, 1500), "memory": "%dMi" % random.randint(6000, 12000)}} for i in range(3)]})
        if len(parts) == 7 and parts[6] == "log":
            name = parts[5]; service = name.split("-")[0]
            self.send_response(200); self.send_header("Content-Type", "text/plain"); self.send_header("Transfer-Encoding", "chunked"); self.end_headers()
            try:
                while True:
                    d = datetime.now(timezone.utc); stamp = d.strftime("%Y-%m-%dT%H:%M:%S.") + "%09dZ" % (d.microsecond * 1000 + random.randint(0, 999))
                    tenant = random.choice(TENANTS); rid = "%08x-0000-4000-8000-%012x" % (random.getrandbits(32), random.getrandbits(48))
                    level = random.choice(["INFO", "INFO", "INFO", "WARN", "ERROR"])
                    text = "%s %s 1 --- [ scheduling-1] com.example.%s.x : tenant=%s request-id=%s pod=%s work done" % (
                        d.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", level, service, tenant, rid, name)
                    data = (stamp + " " + text + "\n").encode()
                    if level == "ERROR":
                        data += (stamp[:-2] + "9Z java.lang.IllegalStateException: boom\n" + stamp[:-2] + "9Z \tat com.example.X.run(X.java:1)\n").encode()
                    self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n"); self.wfile.flush()
                    time.sleep(random.uniform(0.3, 1.2))
            except (BrokenPipeError, ConnectionResetError):
                return
        self._json({"message": "not found"}, 404)


ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 9888), H).serve_forever()
