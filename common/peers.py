"""One-time TLS exchange between the three trusted VMs of an isolated ENV.

There is no preinstalled identity. First contact trusts private network isolation.
"""
from contextlib import ExitStack
import json
from pathlib import Path
import socket
import ssl
import tempfile

from .context import number


def send(conn, data):
    conn.sendall(json.dumps(data).encode() + b"\n")


def receive(conn):
    with conn.makefile("rb") as stream:
        line = stream.readline(32768)
    if not line.endswith(b"\n"):
        raise ValueError("incomplete enrollment")
    return json.loads(line)


def identity(node, index):
    return [node.scope, node.profile, index]


def distribute(rt, node, cfg, generate):
    """Wait for both peers before starting any services."""
    address = (node.ips[0], number(cfg, "ENROLL_PORT", 1024, 65535))
    with rt.limit(1800):
        if node.index != 1:
            def connect():
                return socket.create_connection(address, rt.remaining(4),
                                                source_address=(node.ip, 0))
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            with rt.wait("private enrollment", 1800, connect) as raw:
                raw.settimeout(rt.remaining(1800))
                with context.wrap_socket(raw) as conn:
                    send(conn, identity(node, node.index))
                    data = receive(conn)
                    send(conn, "ok")
                    return data

        data = generate()
        with tempfile.TemporaryDirectory(dir="/run") as tmp:
            key, cert = Path(tmp)/"key", Path(tmp)/"cert"
            rt.run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                   "-subj", "/CN=polar-bootstrap", "-days", "1", "-keyout", key,
                   "-out", cert, sensitive=True)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
        with socket.create_server(address) as server, ExitStack() as stack:
            pending = {ip: i for i, ip in enumerate(node.ips[1:], 2)}
            peers = []
            while pending:
                server.settimeout(rt.remaining(1800))
                raw, (ip, _) = server.accept()
                if ip not in pending:
                    raw.close()
                    continue
                raw.settimeout(rt.remaining(20))
                conn = stack.enter_context(context.wrap_socket(raw, server_side=True))
                if receive(conn) != identity(node, pending.pop(ip)):
                    raise ValueError("wrong ENV, profile or index")
                peers.append(conn)
            for conn in peers:
                send(conn, data)
                if receive(conn) != "ok":
                    raise ValueError("missing enrollment acknowledgement")
        return data
