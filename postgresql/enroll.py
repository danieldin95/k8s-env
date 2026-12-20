"""One-shot certificate enrollment on an isolated, trusted ENV network."""

from contextlib import ExitStack
import json
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import time


def openssl(*args, data=None):
    return subprocess.run(
        ["openssl", *args], input=data, text=True, capture_output=True,
        check=True, timeout=15,
    ).stdout


def requests_for(index, directory):
    # Never transfer a private key, even to the issuer.
    return {
        role: openssl("req", "-new", "-newkey", "rsa:2048", "-nodes",
                      "-keyout", directory / (role + ".key"), "-subj", f"/CN={role}{index}")
        for role in ("pg", "etcd")
    }


def issue(directory, index, ip, requests):
    # Ignore subject and extensions proposed by the peer. Only sign leaf certificates.
    extensions = directory / "leaf.ext"
    extensions.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth,clientAuth\n"
        f"subjectAltName=IP:{ip}\n"
    )
    result = {"ca": (directory / "ca.crt").read_text()}
    for role in ("pg", "etcd"):
        result[role] = openssl(
            "x509", "-req", "-CA", directory / "ca.crt", "-CAkey", directory / "ca.key",
            "-subj", f"/CN={role}{index}", "-days", "397", "-extfile", extensions,
            data=requests[role],
        )
    return result


def send(sock, value):
    sock.sendall(json.dumps(value).encode() + b"\n")


def receive(sock):
    with sock.makefile("rb") as stream:
        line = stream.readline(16384)
    if not line.endswith(b"\n"):
        raise ValueError("invalid enrollment message")
    return json.loads(line)


def enroll(scope, ips, index, port, directory, wait=1800):
    """pg1 signs a single request per peer, restricted by ENV and source IP."""
    requests = requests_for(index, directory)
    address = (ips[0], port)
    deadline = time.monotonic() + wait
    if index == 1:
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            ca = Path(tmp)
            (ca / "req.cnf").write_text("[req]\ndistinguished_name=dn\n[dn]\n")
            openssl("req", "-x509", "-newkey", "rsa:3072", "-nodes", "-days", "398",
                    "-config", ca / "req.cnf", "-addext", "subjectKeyIdentifier=hash",
                    "-subj", "/CN=polar-postgresql", "-addext", "basicConstraints=critical,CA:TRUE",
                    "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                    "-keyout", ca / "ca.key", "-out", ca / "ca.crt")
            certs = issue(ca, index, ips[0], requests)
            pending = {ips[1]: 2, ips[2]: 3}
            # Hold the first peer until both have arrived. Slow apt downloads on
            # pg3 must not consume pg2's etcd readiness budget.
            with socket.create_server(address) as server, ExitStack() as peers:
                replies = []
                server.settimeout(2)
                while pending:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("missing certificate requests")
                    try:
                        conn, (source, _) = server.accept()
                    except socket.timeout:
                        continue
                    if source not in pending:
                        conn.close()
                        continue
                    peers.enter_context(conn)
                    conn.settimeout(30)
                    peer = pending.pop(source)
                    env, number, csrs = receive(conn)
                    if (env, number) != (scope, peer):
                        raise ValueError("peer ENV or index mismatch")
                    replies.append((conn, issue(ca, peer, source, csrs)))
                for conn, reply in replies:
                    send(conn, reply)
                    if receive(conn) != "ok":
                        raise ValueError("missing enrollment acknowledgement")
    else:
        while time.monotonic() < deadline:
            try:
                conn = socket.create_connection(address, 4, source_address=(ips[index-1], 0))
            except OSError:
                time.sleep(2)
                continue
            with conn:
                conn.settimeout(max(1, deadline - time.monotonic()))
                send(conn, [scope, index, requests])
                certs = receive(conn)
                send(conn, "ok")
            break
        else:
            raise TimeoutError("pg1 enrollment unavailable")

    for name in ("ca", "pg", "etcd"):
        (directory / (name + ".crt")).write_text(certs[name])
    for name in ("pg", "etcd"):
        leaf = directory / (name + ".crt")
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_cert_chain(leaf, directory / (name + ".key"))
        openssl("verify", "-CAfile", directory / "ca.crt", "-verify_ip", ips[index-1], leaf)
