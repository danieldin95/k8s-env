"""Idempotent join with at most one reset/retry on a worker."""
from ipaddress import IPv4Network
import re
import subprocess

from . import discovery, k8s_env as helper
from .context import ADMIN, CRI

CERT = "/var/lib/kubelet/pki/kubelet-client-current.pem"
CONF = "/etc/kubernetes/kubelet.conf"
BOOTSTRAP = "/etc/kubernetes/bootstrap-kubelet.conf"


def healthy(ctx):
    if not all(ctx.rt.ok("systemctl", "is-active", "--quiet", service, root=True)
               for service in ("containerd", "kubelet")):
        return False
    if not ctx.has(CERT) or not ctx.has(CONF):
        return False
    flags = ctx.root("cat", "/var/lib/kubelet/kubeadm-flags.env", check=False) or ""
    return bool(re.search(r'--node-ip(?:=|\s+)' + re.escape(ctx.ip) + r'(?=\s|["\x27]|$)', flags))


def reset(ctx):
    if ctx.has(ADMIN, "-e"):
        raise RuntimeError("refusing to reset a control plane")
    ctx.rt.log("resetting residual worker state")
    log = ctx.logs / "kubeadm-reset.log"
    ctx.root("kubeadm", "reset", "-f", "--cri-socket", CRI, timeout=180, output=log, check=False)
    ctx.root("rm", "-rf", "/etc/cni/net.d", "/var/lib/kubelet/pki", CONF, BOOTSTRAP,
             timeout=60, output=log, check=False)
    ctx.rt.service("stop", "kubelet", timeout=30, check=False)


def join(ctx, attempt):
    data = discovery.discover(ctx)
    helper.validate_join(data, ctx.environment, IPv4Network(ctx.cfg.OVERLAY_SUBNET), 6443)
    host, _ = helper.parse_endpoint(data["apiServerEndpoint"])
    path = ctx.render("kubeadm-join.yaml", MASTER_IP=host, WORKER_IP=ctx.ip,
                      WORKER_HOSTNAME=ctx.hostname, JOIN_TOKEN=data["token"],
                      CA_CERT_HASH=data["caCertHashes"][0].split(":")[1])
    try:
        ctx.rt.log(f"kubeadm join {host}:6443 attempt {attempt}")
        ctx.kubeadm("join", path, f"kubeadm-join.attempt{attempt}",
                    ctx.rt.remaining(ctx.cfg.TIMEOUT_KUBEADM_JOIN, 20))
    finally:
        path.unlink(missing_ok=True)


def bootstrap(ctx):
    if ctx.has(ADMIN, "-e"):
        raise RuntimeError("worker label conflicts with existing control plane")
    primary = ctx.cfg.MASTER_IP or str(IPv4Network(ctx.cfg.OVERLAY_SUBNET)[2])
    if primary == ctx.ip and (ctx.cfg.MASTER_IP or not ctx.cfg.SCAN_ENABLED):
        raise ValueError("MASTER_IP equals the worker IP")
    if healthy(ctx):
        ctx.rt.log("worker already joined and healthy")
        return
    if any(ctx.has(path, "-e") for path in (CERT, CONF, BOOTSTRAP)):
        reset(ctx)
    with ctx.rt.limit(ctx.cfg.WAIT_JOIN_SECONDS):
        for attempt in (1, 2):
            try:
                join(ctx, attempt)
                ctx.rt.wait("worker kubelet", ctx.cfg.KUBELET_CHECK_SECONDS, lambda: healthy(ctx), 2)
                return
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, TimeoutError):
                if attempt == 2 or ctx.rt.remaining(45) < 45:
                    raise
                reset(ctx)
