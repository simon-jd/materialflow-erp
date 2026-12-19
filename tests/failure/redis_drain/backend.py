"""Synthetic HTTP boundary. Record every downstream delivery, including duplicates."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

seen = []
lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/keys":
            self.reply(200, json.loads(os.environ["PUBLIC_KEYS"]))
        elif self.path == "/seen":
            with lock:
                self.reply(200, seen)
        else:
            self.reply(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key = self.headers["Idempotency-Key"]
        if not key or not body["lines"] or self.path != "/api/v1/orders":
            self.reply(400, {})
            return
        with lock:
            seen.append(key)
        self.reply(201, {"id": key})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
