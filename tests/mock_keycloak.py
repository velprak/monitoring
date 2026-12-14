#!/usr/bin/env python3
"""Fake Keycloak userinfo endpoint for tests: accepts any bearer token whose signature part is 'good'.
    python3 tests/mock_keycloak.py 9777
"""
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        tok = (self.headers.get("Authorization") or "").split(" ")[-1]
        ok = self.path.endswith("/protocol/openid-connect/userinfo") and tok.endswith(".good")
        body = json.dumps({"preferred_username": "portal.user"} if ok else {"error": "invalid_token"}).encode()
        self.send_response(200 if ok else 401); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

HTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 9777), H).serve_forever()
