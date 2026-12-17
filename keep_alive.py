"""Tiny web server.

Render needs a web service to listen on $PORT, and UptimeRobot pings this
URL every 5 minutes so the free instance does not go to sleep.
"""
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BODY = b"Bot is running"


class Handler(BaseHTTPRequestHandler):
    def _reply(self, with_body):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        if with_body:
            self.wfile.write(BODY)

    def do_GET(self):
        self._reply(True)

    def do_HEAD(self):  # UptimeRobot free plan may use HEAD
        self._reply(False)

    def log_message(self, *args):  # keep logs clean
        pass


def start():
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return port
