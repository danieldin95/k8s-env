"""Validated Kubernetes settings and per-run paths."""
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from itertools import combinations
from pathlib import Path
import re
from types import SimpleNamespace

from common.context import ENV_LABEL, ROOT, labels, manifest, number
from common.runtime import Runtime
from .k8s_env import DNS_LABEL_RE

ADMIN = "/etc/kubernetes/admin.conf"
CRI = "unix:///run/containerd/containerd.sock"
VERSION = r"v\d+\.\d+\.\d+(?:[+-][0-9A-Za-z.-]+)?"
RANGES = {
    "JOIN_PORT": (1, 65535), "OVERLAY_MTU": (576, 65535),
    "GLOBAL_BUDGET_SECONDS": (300, 86400), "WAIT_READY_SECONDS": (10, 86400),
    "WAIT_JOIN_SECONDS": (10, 86400), "WAIT_NETWORK_SECONDS": (1, 3600),
    "WAIT_APISERVER_SECONDS": (5, 3600), "KUBELET_CHECK_SECONDS": (1, 600),
    "JOIN_POLL_SECONDS": (1, 60), "READY_POLL_SECONDS": (1, 60),
    "TIMEOUT_APT_UPDATE": (10, 3600), "TIMEOUT_APT_INSTALL": (30, 7200),
    "TIMEOUT_KUBEADM_INIT": (30, 7200), "TIMEOUT_KUBEADM_JOIN": (30, 7200),
    "TIMEOUT_KUBECTL": (5, 600), "TIMEOUT_CNI_APPLY": (10, 1800),
    "SCAN_ENABLED": (0, 1), "SCAN_AFTER_SECONDS": (0, 3600),
    "SCAN_INTERVAL_SECONDS": (1, 3600), "SCAN_CONCURRENCY": (1, 512),
    "SCAN_MAX_HOSTS": (2, 65534),
}


def member(hostname, text):
    if len(hostname) > 63 or not DNS_LABEL_RE.fullmatch(hostname):
        raise ValueError("hostname must be a DNS-1123 label")
    values = labels(text)
    count = number(values, "nodes", 2, 16)
    if values["nodes"] != str(count):
        raise ValueError("invalid nodes label")
    roles = [values.get(key, "false") for key in ("master", "worker")]
    if sorted(roles) != ["false", "true"]:
        raise ValueError("set exactly one of master=true or worker=true")
    return ("master" if roles[0] == "true" else "worker", values.get(ENV_LABEL, "polar"), count)


def config(env):
    fields = "KUBE_APT KUBE_APT_KEY IMAGE_REPO DNS_IMAGE_REPO K8S_VERSION K8S_PKG_SUFFIX " \
             "CNI FLANNEL_IMAGE_REPO FLANNEL_MANIFEST OVERLAY_SUBNET SERVICE_CIDR POD_CIDR " \
             "MASTER_IP NODE_IP KUBELET_RESOLV_CONF JOIN_TOKEN_TTL SCAN_CONNECT_TIMEOUT"
    c = SimpleNamespace(**{name: env.get(name, "") for name in fields.split()})
    for name, bounds in RANGES.items():
        setattr(c, name, number(env, name, *bounds))
    if c.CNI != "flannel" or c.JOIN_PORT == 6443:
        raise ValueError("expected Flannel and JOIN_PORT distinct from 6443")
    c.FLANNEL_MANIFEST = manifest(c.FLANNEL_MANIFEST)
    if not re.fullmatch(r"https?://\S+", c.KUBE_APT):
        raise ValueError("invalid KUBE_APT")
    c.KUBE_APT = c.KUBE_APT.rstrip("/") + "/"
    if c.KUBE_APT_KEY and not re.fullmatch(r"(?:https?://|file://|/)\S+", c.KUBE_APT_KEY):
        raise ValueError("invalid KUBE_APT_KEY")
    for field in ("IMAGE_REPO", "DNS_IMAGE_REPO", "FLANNEL_IMAGE_REPO"):
        value = getattr(c, field).rstrip("/")
        if not value and field == "FLANNEL_IMAGE_REPO":
            continue
        if not re.fullmatch(r"[A-Za-z0-9._-][A-Za-z0-9._/-]*", value):
            raise ValueError(f"invalid {field}")
        setattr(c, field, value)
    if c.K8S_VERSION not in ("", "auto") and (
            not re.fullmatch(VERSION, c.K8S_VERSION) or
            not re.fullmatch(r"[0-9A-Za-z.+~-]+", c.K8S_PKG_SUFFIX)):
        raise ValueError("invalid K8S_VERSION or K8S_PKG_SUFFIX")
    if not re.fullmatch(r"(?:\d+(?:\.\d+)?[smh])+", c.JOIN_TOKEN_TTL):
        raise ValueError("invalid JOIN_TOKEN_TTL")
    if c.KUBELET_RESOLV_CONF not in ("", "none") and not c.KUBELET_RESOLV_CONF.startswith("/"):
        raise ValueError("invalid KUBELET_RESOLV_CONF")
    c.SCAN_CONNECT_TIMEOUT = float(c.SCAN_CONNECT_TIMEOUT)
    if not 0 < c.SCAN_CONNECT_TIMEOUT < float("inf"):
        raise ValueError("invalid SCAN_CONNECT_TIMEOUT")
    nets = [IPv4Network(v) for v in (c.OVERLAY_SUBNET, c.POD_CIDR, c.SERVICE_CIDR)]
    if nets[0].prefixlen > 30 or any(a.overlaps(b) for a, b in combinations(nets, 2)):
        raise ValueError("overlay too small or overlapping CIDRs")
    for ip in (c.MASTER_IP, c.NODE_IP):
        if ip and IPv4Address(ip) not in nets[0]:
            raise ValueError("NODE_IP and MASTER_IP must be overlay addresses")
    return c


@dataclass
class Cluster:
    rt: Runtime
    cfg: SimpleNamespace
    home: Path
    work: Path
    hostname: str
    role: str
    environment: str
    nodes: int
    ip: str = ""
    version: str = ""
    pause: str = ""

    @property
    def logs(self):
        return self.home / "k8s-env-logs"

    @property
    def kubeconfig(self):
        return self.home / ".kube/config"

    def kube(self, *args, admin=False, timeout=None, request_timeout=15, **opts):
        return self.rt.run("kubectl", "--kubeconfig", ADMIN if admin else self.kubeconfig,
                           f"--request-timeout={request_timeout}s", *args, root=admin,
                           timeout=timeout or self.cfg.TIMEOUT_KUBECTL, **opts)

    def root(self, *args, **opts):
        return self.rt.run(*args, root=True, **opts)

    def has(self, path, flag="-s"):
        return self.rt.ok("test", flag, path, root=True)

    def install(self, path, content):
        src = self.work / Path(path).name
        src.write_text(content)
        self.root("install", "-D", "-m", "0644", src, path)

    def render(self, name, **values):
        template = (ROOT / "k8s" / (name + ".tmpl")).read_text()
        content = re.sub(r"\{\{([A-Z0-9_]+)\}\}", lambda m: values[m[1]], template)
        path = self.work / name
        with path.open("x") as f:
            path.chmod(0o600)
            f.write(content)
        return path

    def kubeadm(self, action, config, name, seconds):
        # Only persist redacted output, including in the 0600 root-owned copy.
        log = self.logs / (name + ".redacted.log")
        log.write_text("")
        try:
            self.root("kubeadm", action, "--config", config,
                      *(["--skip-token-print"] if action == "init" else []),
                      timeout=seconds, output=log)
        finally:
            self.root("install", "-m", "0600", log, self.logs / (name + ".log"), check=False)
