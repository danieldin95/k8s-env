"""Fresh Ubuntu members with statically assigned private addresses."""
from dataclasses import dataclass
import ipaddress
import os
from pathlib import Path
import shutil

from . import packages
from .context import ENV_LABEL, labels, number, read_labels
from .launch import settings
from .network import interfaces, overlay_ip
from .runtime import Runtime, log


@dataclass(frozen=True)
class Member:
    profile: str
    scope: str
    index: int
    ips: tuple

    @property
    def ip(self):
        return self.ips[self.index - 1]

    @property
    def name(self):
        return f"{self.profile}{self.index}"


def topology(profile, text, prefix):
    values = labels(text)
    count = 1 if profile == "harbor" else 3
    if (not values.get(ENV_LABEL) or values.get("nodes") != str(count)
            or values.get(profile) != "true"
            or any(values.get(k) == "true" for k in
                   ("master", "worker", "postgresql", "redis", "ceph", "harbor") if k != profile)):
        raise ValueError(f"expected {count} {profile} members with index labels")
    index = number(values, "index", 1, count)
    network = ipaddress.IPv4Network(prefix)
    if network.prefixlen > 29 or not any(network.subnet_of(ipaddress.IPv4Network(block))
            for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("use a dedicated private IPv4 subnet with at least eight addresses")
    return Member(profile, values[ENV_LABEL], index,
                  tuple(str(network[i+2]) for i in range(count)))


def prepare(profile, paths, dependencies, mask=()):
    cfg = settings(profile)
    rt = Runtime(number(cfg, "GLOBAL_BUDGET_SECONDS", 300, 86400))
    release = Path("/etc/os-release").read_text().splitlines()
    if os.geteuid() or "ID=ubuntu" not in release or 'VERSION_ID="24.04"' not in release:
        raise RuntimeError("requires root on Ubuntu 24.04")
    os.umask(0o077)
    prefix = cfg["OVERLAY_SUBNET"]
    member = topology(profile, read_labels(), prefix)
    mtu = number(cfg, "OVERLAY_MTU", 1280, 9000)
    log(f"ENV={member.scope} member={member.name} address={member.ip}")
    rt.wait("private interface", 120, lambda: overlay_ip(
        interfaces(rt.run), prefix, member.ip, mtu))
    for path in paths:
        if os.path.lexists(path):
            raise RuntimeError(f"fresh VM required, found {path}")
    if mask:
        rt.service("mask", *mask)
    packages.mirror(rt, cfg["UBUNTU_MIRROR"])
    logfile = Path(f"/var/log/polar-{profile}.log")
    packages.apt(rt, logfile, 1200, strict=True)
    packages.apt(rt, logfile, 1200, "openssl", *dependencies)
    return rt, member, cfg


def write(path, value, owner="root", mode=0o600):
    path.write_text(value)
    path.chmod(mode)
    shutil.chown(path, user=owner, group=owner)
