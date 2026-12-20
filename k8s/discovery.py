"""Short-lived, overlay-only join endpoint. Never log or persist the HTTP payload."""
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Network
import json
from threading import Thread
import time

from . import k8s_env as helper


@contextmanager
def publish(ctx, token, digest):
    path = f"/{ctx.environment}/join.json"
    body = json.dumps({
        "schema": 1, "environment": ctx.environment,
        "apiServerEndpoint": f"{ctx.ip}:6443", "masterHostname": ctx.hostname,
        "token": token, "caCertHashes": ["sha256:" + digest],
        "tokenTTL": ctx.cfg.JOIN_TOKEN_TTL,
        "issuedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }).encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def do_GET(self):
            if self.path != path:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer((ctx.ip, ctx.cfg.JOIN_PORT), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.2,), daemon=True)
        thread.start()
        try:
            helper.fetch_join_data(ctx.ip, server.server_port, ctx.environment,
                                   IPv4Network(ctx.cfg.OVERLAY_SUBNET), 6443, 3)
            ctx.rt.log(f"join endpoint ready on {ctx.ip}:{server.server_port}")
            yield
        finally:
            server.shutdown()
            thread.join(timeout=2)


def discover(ctx):
    c = ctx.cfg
    net = IPv4Network(c.OVERLAY_SUBNET)
    primary = c.MASTER_IP or str(net[2])
    if primary == ctx.ip:
        if c.MASTER_IP or not c.SCAN_ENABLED:
            raise ValueError("master candidate is the worker's own IP")
        primary = None
    next_scan = time.monotonic() + c.SCAN_AFTER_SECONDS if primary else 0

    def probe():
        nonlocal next_scan
        if primary:
            try:
                return helper.fetch_join_data(primary, c.JOIN_PORT, ctx.environment,
                                              net, 6443, ctx.rt.remaining(2))
            except helper.JoinInfoError:
                pass
        if c.SCAN_ENABLED and time.monotonic() >= next_scan and ctx.rt.remaining(13) > 12:
            result = helper.scan_join(net, c.JOIN_PORT, ctx.environment, 6443, [ctx.ip],
                                      c.SCAN_MAX_HOSTS, min(c.SCAN_CONNECT_TIMEOUT, 2),
                                      c.SCAN_CONCURRENCY, 8)
            next_scan = time.monotonic() + c.SCAN_INTERVAL_SECONDS
            if result:
                return result[1]

    return ctx.rt.wait("worker join information", c.WAIT_JOIN_SECONDS, probe, c.JOIN_POLL_SECONDS)
