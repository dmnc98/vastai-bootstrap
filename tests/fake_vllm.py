#!/usr/bin/env python3
"""Stand-in for the `vllm` binary: same CLI shape, no GPU. Echoes back what it was given."""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

time.sleep(3)  # "loading the model"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        if self.path == "/v1/stream":
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for i in range(3):
                self.wfile.write(b"data: %d\n\n" % i)
                self.wfile.flush()
                time.sleep(1)
            return
        body = json.dumps({"path": self.path, "argv": sys.argv[1:], "env": sorted(os.environ), "headers": dict(self.headers)})
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body.encode())
        if self.path == "/v1/crash":
            self.wfile.flush()
            os._exit(1)

    def log_message(self, *args):
        pass


args = sys.argv
host, port = args[args.index("--host") + 1], int(args[args.index("--port") + 1])
ThreadingHTTPServer((host, port), Handler).serve_forever()
