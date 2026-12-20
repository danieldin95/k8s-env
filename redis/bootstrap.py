"""One primary, two replicas and a voting Sentinel on each member."""
import os
from pathlib import Path
import secrets
import shutil
import sys

from common.guest import prepare, write
from common.peers import distribute
from common.runtime import entry, log

DATA = Path("/var/lib/polar-redis")
GROUP = "polar"


def configs(node, password):
    common = f"""bind 127.0.0.1 {node.ip}
protected-mode yes
requirepass {password}
dir {DATA}
daemonize no
"""
    server = common + f"""port 6379
masterauth {password}
replica-announce-ip {node.ip}
replica-read-only yes
appendonly yes
appendfsync everysec
"""
    if node.index != 1:
        server += f"replicaof {node.ips[0]} 6379\n"
    sentinel = common + f"""port 26379
sentinel announce-ip {node.ip}
sentinel monitor {GROUP} {node.ips[0]} 6379 2
sentinel auth-pass {GROUP} {password}
sentinel down-after-milliseconds {GROUP} 10000
sentinel failover-timeout {GROUP} 60000
sentinel parallel-syncs {GROUP} 1
"""
    return {"redis": server, "sentinel": sentinel}


def configure(rt, node, password):
    DATA.mkdir(mode=0o700)
    shutil.chown(DATA, user="redis", group="redis")
    write(Path("/etc/polar-redis.password"), password + "\n")
    for role, config in configs(node, password).items():
        # Redis and Sentinel persist topology changes by rewriting these files.
        path = DATA / f"{role}.conf"
        write(path, config, "redis")
        unit = f"polar-{role}.service"
        flag = " --sentinel" if role == "sentinel" else ""
        write(Path("/etc/systemd/system") / unit, f"""[Unit]
Description=PolarStar {role}
After=network-online.target
Wants=network-online.target

[Service]
User=redis
Group=redis
WorkingDirectory={DATA}
ExecStart=/usr/bin/redis-server {path}{flag}
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths={DATA}

[Install]
WantedBy=multi-user.target
""", mode=0o644)
    rt.service("daemon-reload")
    rt.service("enable", "--now", "polar-redis.service", "polar-sentinel.service", timeout=60)


def ready(cli, ips):
    for i, ip in enumerate(ips):
        info = dict(line.split(":", 1) for line in
                    cli(ip, 6379, "INFO", "replication").splitlines() if ":" in line)
        if not i:
            if info.get("role") != "master" or info.get("connected_slaves") != "2":
                return False
        elif (info.get("role") != "slave" or info.get("master_host") != ips[0]
              or info.get("master_link_status") != "up"):
            return False
        if cli(ip, 26379, "SENTINEL", "get-master-addr-by-name", GROUP).splitlines() != [ips[0], "6379"]:
            return False
        if not cli(ip, 26379, "SENTINEL", "ckquorum", GROUP).startswith("OK 3 "):
            return False
    return True


def verify(rt, ips):
    def cli(ip, port, *args):
        return rt.run("redis-cli", "-e", "--raw", "-h", ip, "-p", port, *args,
                      timeout=5, sensitive=True)

    rt.wait("three Sentinels and two connected replicas", 480, lambda: ready(cli, ips))
    value = secrets.token_hex(16)
    key = "polar:probe:" + value
    if cli(ips[0], 6379, "SET", key, value, "EX", 120) != "OK":
        raise RuntimeError("Redis write failed")
    try:
        rt.wait("Redis replication", 60, lambda: all(
            cli(ip, 6379, "GET", key) == value for ip in ips[1:]))
    finally:
        cli(ips[0], 6379, "DEL", key)
    log("redis1 primary, two replicas and three Sentinels verified")


def main():
    rt, node, cfg = prepare("redis", [DATA, "/etc/redis", "/var/lib/redis",
                                      "/etc/polar-redis.password"],
                            ["redis-server", "redis-tools"],
                            ["redis.service", "redis-server.service"])
    password = distribute(rt, node, cfg, lambda: secrets.token_hex(32))
    if not isinstance(password, str) or len(password) != 64 or not all(
            c in "0123456789abcdef" for c in password):
        raise ValueError("invalid Redis enrollment")
    configure(rt, node, password)
    os.environ["REDISCLI_AUTH"] = password
    verify(rt, node.ips)


if __name__ == "__main__":
    sys.exit(entry(main))
