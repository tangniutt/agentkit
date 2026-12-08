"""Tiny stand-in for a local new-api gateway: GET /api/status -> 200 {"success": true}.

usage: python stub_gateway.py PORT [--delay S] [--ttl S]
  --delay  seconds to sleep before listening (a slow start)
  --ttl    exit after this many seconds (keeps fixtures from leaking processes)
"""
import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

ap = argparse.ArgumentParser()
ap.add_argument("port", type=int)
ap.add_argument("--delay", type=float, default=0)
ap.add_argument("--ttl", type=float, default=0)
a = ap.parse_args()


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path.split("?")[0] == "/api/status"
        body = json.dumps({"success": ok, "data": {"version": "stub"}} if ok else {"success": False}).encode()
        self.send_response(200 if ok else 404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


time.sleep(a.delay)
srv = HTTPServer(("127.0.0.1", a.port), H)
if a.ttl:
    threading.Timer(a.ttl, srv.shutdown).start()
srv.serve_forever()
