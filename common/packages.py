"""Ubuntu package operations shared by all three profiles."""
import re
from pathlib import Path


def mirror(rt, url, backup=None):
    if not url:
        return
    if not re.fullmatch(r"https?://[a-zA-Z0-9./:_-]+", url):
        raise ValueError("invalid UBUNTU_MIRROR")
    for path in map(Path, ("/etc/apt/sources.list", "/etc/apt/sources.list.d/ubuntu.sources")):
        if path.is_file():
            if backup:
                rt.run("cp", "-p", path, backup / (path.name + ".bak"), root=True)
            rt.run("sed", "-i", "-E",
                   r"s#https?://(archive|security)\.ubuntu\.com/ubuntu#" + url + "#g",
                   path, root=True)


def apt(rt, logfile, timeout, *packages, strict=False):
    action = ["install", "-y", "--no-install-recommends", *packages] if packages else ["update"]
    if strict and not packages:
        action.append("--error-on=any")
    rt.log(f"apt-get {action[0]} {' '.join(packages)} (log: {logfile})")
    rt.run("env", "DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_MODE=a",
           "apt-get", "-o", "Acquire::Retries=3", "-o", "DPkg::Lock::Timeout=120",
           "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold",
           *action, root=True, timeout=timeout, output=logfile)
