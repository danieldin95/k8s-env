"""Bootstrap a fresh three-member PolarStar ENV on Ubuntu 24.04."""

import http.client
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import ssl
import sys
import tempfile

from common import packages
from common.context import ENV_LABEL, labels, read_labels
from common.network import interfaces, overlay_ip
from common.runtime import Runtime, entry, log
from .enroll import enroll


CONF = Path("/etc/polar-postgresql")
PGDATA = "/var/lib/postgresql/polar"
PGBIN = "/usr/lib/postgresql/16/bin"
SOCKET_DIR = "/run/polar-patroni"
LOG = Path("/var/log/polar-postgresql.log")


def topology(text, prefix):
    values = labels(text)
    if (values.get("nodes") != "3" or values.get("postgresql") != "true"
            or values.get("index") not in ("1", "2", "3")
            or any(values.get(k) == "true" for k in ("master", "worker"))):
        raise ValueError("expected nodes=3, postgresql=true and index=1, 2 or 3")
    scope = values.get(ENV_LABEL)
    if not scope:
        raise ValueError("missing or invalid ENV name")
    net = ipaddress.IPv4Network(prefix)
    if net.prefixlen > 29 or not net.is_private or net.is_loopback or net.is_link_local:
        raise ValueError("expected an isolated private IPv4 prefix with at least 8 addresses")
    return scope, int(values["index"]), [str(net[i]) for i in (2, 3, 4)]


def network_ready(interfaces, prefix, mtu, expected):
    return bool(overlay_ip(interfaces, prefix, expected, mtu))


def install(rt, mirror):
    rt.service("mask", "etcd.service", "patroni.service", "postgresql.service")
    packages.mirror(rt, mirror)
    packages.apt(rt, LOG, 1200, strict=True)
    packages.apt(rt, LOG, 1200, "postgresql-common", "openssl")
    with Path("/etc/postgresql-common/createcluster.conf").open("a") as settings:
        settings.write("\ncreate_main_cluster = false\n")
    packages.apt(rt, LOG, 1200, "postgresql-16", "postgresql-client-16",
                 "patroni", "python3-etcd", "etcd-server", "etcd-client")
    if rt.run("pg_lsclusters", "--no-header"):
        raise RuntimeError("unexpected PostgreSQL cluster, refusing to continue")


def endpoints(ips):
    return [f"https://{ip}:2379" for ip in ips]


def etcd_config(scope, ips, index):
    ip = ips[index-1]
    initial = ",".join(f"pg{i}=https://{addr}:2380" for i, addr in enumerate(ips, 1))
    options = {
        "NAME": f"pg{index}", "DATA_DIR": "/var/lib/polar-etcd",
        "INITIAL_CLUSTER": initial, "INITIAL_CLUSTER_TOKEN": f"polar-{scope}",
        "INITIAL_CLUSTER_STATE": "new",
        "LISTEN_PEER_URLS": f"https://{ip}:2380",
        "INITIAL_ADVERTISE_PEER_URLS": f"https://{ip}:2380",
        "LISTEN_CLIENT_URLS": endpoints(ips)[index-1],
        "ADVERTISE_CLIENT_URLS": endpoints(ips)[index-1],
    }
    for prefix in ("", "PEER_"):
        options[prefix + "TRUSTED_CA_FILE"] = CONF / "ca.crt"
        options[prefix + "CERT_FILE"] = CONF / "etcd.crt"
        options[prefix + "KEY_FILE"] = CONF / "etcd.key"
        options[prefix + "CLIENT_CERT_AUTH"] = "true"
    return "".join(f"ETCD_{key}={value}\n" for key, value in options.items())


def patroni_config(scope, ips, index, prefix):
    ip = ips[index-1]
    ca, cert, key = (str(CONF / name) for name in ("ca.crt", "pg.crt", "pg.key"))
    auth = dict(sslmode="verify-full", sslcert=cert, sslkey=key, sslrootcert=ca)
    # Map only certificates issued for PG, never the dedicated etcd certificates.
    hba = ["local all postgres peer"]
    ident = []
    for i, addr in enumerate(ips, 1):
        for database, role in (("all", "postgres"), ("replication", "replicator")):
            hba.append(f"hostssl {database} {role} {addr}/32 cert map=node{i}")
            ident.append(f"node{i} pg{i} {role}")
    hba += ["host all postgres,replicator all reject",
            f"hostssl all all {prefix} scram-sha-256"]
    return {
        "scope": scope, "name": f"pg{index}",
        "etcd3": {"hosts": [f"{addr}:2379" for addr in ips], "protocol": "https",
                  "cacert": ca, "cert": cert, "key": key},
        "restapi": {"listen": f"{ip}:8008", "connect_address": f"{ip}:8008",
                    "certfile": cert, "keyfile": key, "cafile": ca, "verify_client": "required"},
        "ctl": {"certfile": cert, "keyfile": key, "cacert": ca},
        "bootstrap": {
            "dcs": {"ttl": 30, "loop_wait": 10, "retry_timeout": 10,
                    "maximum_lag_on_failover": 1048576,
                    "postgresql": {"use_pg_rewind": True, "use_slots": True}},
            "initdb": [{"encoding": "UTF8"}, {"locale": "C.UTF-8"}, "data-checksums",
                       {"auth-local": "peer"}, {"auth-host": "reject"}],
        },
        "postgresql": {
            "listen": f"{ip}:5432", "connect_address": f"{ip}:5432",
            "bin_dir": PGBIN, "data_dir": PGDATA, "use_unix_socket": True,
            "parameters": {"ssl": "on", "ssl_ca_file": ca, "ssl_cert_file": cert,
                           "ssl_key_file": key, "unix_socket_directories": SOCKET_DIR,
                           "password_encryption": "scram-sha-256"},
            "authentication": {"superuser": dict(username="postgres", **auth),
                               "replication": dict(username="replicator", **auth)},
            "pg_hba": hba, "pg_ident": ident,
        },
    }


def unit(user, command, settings):
    return f"""[Unit]
Description=PolarStar PostgreSQL cluster ({user})
After=network-online.target
Wants=network-online.target

[Service]
User={user}
{settings}
ExecStart={command}
Restart=on-failure
RestartSec=5
TimeoutStopSec=120
UMask=0077

[Install]
WantedBy=multi-user.target
"""


def configure(rt, scope, ips, index, prefix, directory):
    for filename in ("ca.crt", "etcd.crt", "pg.crt", "etcd.key", "pg.key"):
        path = CONF / filename
        shutil.copyfile(directory / filename, path)
        if filename.endswith(".key"):
            path.chmod(0o600)
            shutil.chown(path, user="postgres" if filename == "pg.key" else "etcd")
        else:
            path.chmod(0o644)
    (CONF / "etcd.env").write_text(etcd_config(scope, ips, index))
    # JSON is valid YAML. Use the stdlib encoder to keep label values literal.
    config = CONF / "patroni.yml"
    config.write_text(json.dumps(patroni_config(scope, ips, index, prefix), indent=2) + "\n")
    config.chmod(0o640)
    shutil.chown(config, group="postgres")
    Path(PGDATA).mkdir(mode=0o700)
    shutil.chown(PGDATA, user="postgres", group="postgres")
    units = Path("/etc/systemd/system")
    (units / "polar-etcd.service").write_text(unit(
        "etcd", "/usr/bin/etcd",
        f"EnvironmentFile={CONF}/etcd.env\nStateDirectory=polar-etcd\nStateDirectoryMode=0700"))
    (units / "polar-patroni.service").write_text(unit(
        "postgres", f"/usr/bin/patroni {config}",
        "RuntimeDirectory=polar-patroni\nKillMode=mixed\nWorkingDirectory=/var/lib/postgresql"))
    rt.service("daemon-reload")


def etcd_ready(rt, ips):
    rt.run("env", "ETCDCTL_API=3", "etcdctl", "--endpoints=" + ",".join(endpoints(ips)),
        f"--cacert={CONF}/ca.crt", f"--cert={CONF}/pg.crt", f"--key={CONF}/pg.key",
        "--command-timeout=6s", "endpoint", "health", timeout=12)
    return True


def patroni_role(ip, context):
    for role in ("primary", "replica"):
        conn = http.client.HTTPSConnection(ip, 8008, context=context, timeout=3)
        try:
            conn.request("GET", "/" + role)
            if conn.getresponse().status == 200:
                return role
        finally:
            conn.close()


def sql(rt, ip, statement):
    dsn = (f"host={ip} user=postgres dbname=postgres connect_timeout=3 sslmode=verify-full "
           f"sslrootcert={CONF}/ca.crt sslcert={CONF}/pg.crt sslkey={CONF}/pg.key")
    return rt.run("runuser", "-u", "postgres", "--", f"{PGBIN}/psql", "-XAtqw",
               "-v", "ON_ERROR_STOP=1", "-d", dsn, "-c", statement, timeout=10)


def cluster_ready(rt, ips, context):
    roles = [patroni_role(ip, context) for ip in ips]
    if roles.count("primary") != 1 or roles.count("replica") != 2:
        return None
    primary = ips[roles.index("primary")]
    streams = sql(rt, primary, "SELECT host(client_addr) FROM pg_stat_replication "
                           "WHERE state='streaming' AND usename='replicator'")
    if sorted(streams.splitlines()) == sorted(ip for ip in ips if ip != primary):
        return primary


def verify_replication(rt, ips, primary):
    # All three bootstraps may run at once. Never reuse another member's probe.
    nonce = secrets.token_hex(12)
    table = f"public.polar_probe_{nonce}"
    sql(rt, primary, f"CREATE TABLE {table} (value text); INSERT INTO {table} VALUES ('{nonce}')")
    try:
        for replica in ips:
            if replica != primary:
                rt.wait(f"WAL replay on {replica}", 120, lambda: sql(
                    rt, replica, f"SELECT value FROM {table} WHERE pg_is_in_recovery()") == nonce)
    finally:
        sql(rt, primary, f"DROP TABLE {table}")


def main(prefix, mtu, port, mirror, budget):
    rt = Runtime(budget)
    os.umask(0o077)
    scope, index, ips = topology(read_labels(), prefix)
    if not 1024 <= port <= 65535 or port in (2379, 2380, 5432, 8008):
        raise ValueError("invalid enrollment port")
    release = Path("/etc/os-release").read_text().splitlines()
    if os.geteuid() != 0 or "ID=ubuntu" not in release or 'VERSION_ID="24.04"' not in release:
        raise RuntimeError("requires root on Ubuntu 24.04")
    log(f"ENV={scope} member=pg{index} address={ips[index-1]}")
    rt.wait("overlay", 120, lambda: network_ready(
        interfaces(rt.run), prefix, mtu, ips[index-1]))
    for path in (CONF, Path("/var/lib/polar-etcd"), Path("/var/lib/etcd"),
                 Path("/var/lib/postgresql"), Path("/etc/postgresql"), Path("/etc/patroni")):
        if path.exists():
            raise RuntimeError(f"fresh VM required, found {path}")
    CONF.mkdir()
    CONF.chmod(0o755)
    log(f"installing packages, see {LOG}")
    install(rt, mirror)
    log("enrolling TLS certificates on private network")
    with tempfile.TemporaryDirectory(dir="/run") as tmp:
        enroll(scope, ips, index, port, Path(tmp))
        configure(rt, scope, ips, index, prefix, Path(tmp))
    rt.service("enable", "--now", "polar-etcd.service", timeout=60)
    rt.wait("three healthy etcd endpoints", 300, lambda: etcd_ready(rt, ips))
    rt.service("enable", "--now", "polar-patroni.service", timeout=60)
    context = ssl.create_default_context(cafile=str(CONF / "ca.crt"))
    context.load_cert_chain(CONF / "pg.crt", CONF / "pg.key")
    primary = rt.wait("one primary and two streaming replicas", 900,
                       lambda: cluster_ready(rt, ips, context))
    verify_replication(rt, ips, primary)
    if cluster_ready(rt, ips, context) != primary or not etcd_ready(rt, ips):
        raise RuntimeError("cluster changed while checking replication")
    log(f"primary={primary} two streaming replicas confirmed")


if __name__ == "__main__":
    sys.exit(entry(lambda: main(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]),
                                sys.argv[4], int(sys.argv[5]))))
