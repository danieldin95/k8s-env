"""Ubuntu host preparation for master and workers."""
import re
import shutil
from pathlib import Path

from common import network, packages
from .context import CRI, VERSION
from .k8s_env import patch_containerd_text


def prerequisites(ctx):
    ctx.root("true")
    if "ID=ubuntu" not in Path("/etc/os-release").read_text().splitlines():
        raise RuntimeError("Ubuntu required")
    if ctx.rt.run("stat", "-fc", "%T", "/sys/fs/cgroup") != "cgroup2fs":
        raise RuntimeError("cgroup v2 required")
    if not any(ctx.hostname in line.partition("#")[0].split()
               for line in Path("/etc/hosts").read_text().splitlines()):
        ctx.root("tee", "-a", "/etc/hosts", data=f"\n127.0.1.1 {ctx.hostname}\n".encode())
    if shutil.which("timedatectl"):
        if ctx.rt.run("timedatectl", "show", "-p", "NTPSynchronized", "--value", check=False) != "yes":
            ctx.rt.service("enable", "--now", "systemd-timesyncd", check=False)


def kernel(ctx):
    ctx.root("swapoff", "-a", timeout=60, check=False)
    if ctx.root("swapon", "--show", "--noheadings"):
        raise RuntimeError("swap is still active")
    if ctx.has("/etc/fstab", "-f"):
        pattern = r"^[[:space:]]*[^#[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]+swap[[:space:]]"
        ctx.root("sed", "-Ei", f"/{pattern}/s/^/# /", "/etc/fstab")
        if ctx.rt.ok("grep", "-Eq", pattern, "/etc/fstab", root=True):
            raise RuntimeError("active swap entry in /etc/fstab")
    modules = ["overlay", "br_netfilter", "vxlan"]
    ctx.install("/etc/modules-load.d/k8s.conf", "\n".join(modules) + "\n")
    for module in modules:
        ctx.root("modprobe", module, timeout=30)
    keys = ("net.ipv4.ip_forward", "net.bridge.bridge-nf-call-iptables",
            "net.bridge.bridge-nf-call-ip6tables")
    path = "/etc/sysctl.d/99-k8s-env.conf"
    ctx.install(path, "".join(f"{key} = 1\n" for key in keys))
    ctx.root("sysctl", "-p", path, timeout=60)
    for key in keys:
        if ctx.root("sysctl", "-n", key) != "1":
            raise RuntimeError(f"failed to enable {key}")


def install_packages(ctx):
    c = ctx.cfg
    log = ctx.logs / "apt.log"
    packages.apt(ctx.rt, log, c.TIMEOUT_APT_UPDATE)
    packages.apt(ctx.rt, log, c.TIMEOUT_APT_INSTALL, "apt-transport-https", "ca-certificates",
                 "curl", "gnupg", "containerd", "conntrack", "iptables", "iproute2", "ethtool",
                 "socat", "openssl", "python3")
    keyring = "/etc/apt/keyrings/kubernetes-apt-keyring.gpg"
    if not ctx.has(keyring):
        source = c.KUBE_APT_KEY or c.KUBE_APT + "Release.key"
        key = ctx.work / "kubernetes-release.key"
        if source.startswith(("/", "file://")):
            shutil.copyfile(source.removeprefix("file://"), key)
        else:
            ctx.rt.run("curl", "-fsSL", "--retry", "2", "--connect-timeout", "15",
                       source, "-o", key, timeout=90)
        gpg = ctx.work / "keyring.gpg"
        ctx.rt.run("gpg", "--dearmor", "--yes", "-o", gpg, key, timeout=30)
        ctx.root("install", "-D", "-m", "0644", gpg, keyring)
    ctx.install("/etc/apt/sources.list.d/kubernetes.list",
                f"deb [signed-by={keyring}] {c.KUBE_APT} /\n")
    packages.apt(ctx.rt, log, c.TIMEOUT_APT_UPDATE)
    tools = ("kubeadm", "kubelet", "kubectl", "cri-tools")
    pin = "" if c.K8S_VERSION in ("", "auto") else f"={c.K8S_VERSION[1:]}-{c.K8S_PKG_SUFFIX}"
    packages.apt(ctx.rt, log, c.TIMEOUT_APT_INSTALL, *(name + pin for name in tools))
    if ctx.root("apt-mark", "hold", *tools, timeout=30, check=False) is None:
        ctx.rt.log("WARN: apt-mark hold failed")
    ctx.rt.service("enable", "kubelet", timeout=60)


def resolve_images(ctx):
    ctx.version = ctx.rt.run("kubeadm", "version", "-o", "short").strip()
    if not re.fullmatch(VERSION, ctx.version):
        raise RuntimeError("invalid installed kubeadm version")
    repo = ctx.cfg.IMAGE_REPO
    for extra in (["--image-repository", repo], []):
        images = ctx.root("kubeadm", "config", "images", "list", "--kubernetes-version",
                          ctx.version, *extra, timeout=40, check=False)
        match = re.search(r"^\S+/pause:(\S+)$", images or "", re.M)
        if match:
            ctx.pause = match[0] if extra else f"{repo}/pause:{match[1]}"
            (ctx.logs / "kubeadm-images.txt").write_text(images + "\n")
            ctx.rt.log(f"kubeadm={ctx.version} pause={ctx.pause}")
            return
    raise RuntimeError("cannot resolve kubeadm pause image")


def containerd(ctx):
    path = "/etc/containerd/config.toml"
    text = ""
    if ctx.has(path):
        text = ctx.root("cat", path, sensitive=True) + "\n"
        (ctx.logs / "containerd-config.before.toml").write_text(text)
    if not re.search(r"io\.containerd\.(cri\.v1|grpc\.v1\.cri)", text):
        text = ctx.root("containerd", "config", "default", timeout=40) + "\n"
    ctx.install(path, patch_containerd_text(text, ctx.pause))
    ctx.rt.service("enable", "containerd", timeout=60)
    ctx.rt.service("restart", "containerd", timeout=60)

    def ready():
        return (ctx.rt.ok("systemctl", "is-active", "--quiet", "containerd", root=True)
                and ctx.rt.ok("crictl", "--runtime-endpoint", CRI, "--image-endpoint", CRI,
                              "version", timeout=15, root=True)
                and ctx.has("/run/containerd/containerd.sock", "-S"))

    ctx.rt.wait("containerd and CRI", 45, ready, 1)
    ctx.install("/etc/crictl.yaml", f'runtime-endpoint: "{CRI}"\nimage-endpoint: "{CRI}"\ntimeout: 10\n')


def firewall(ctx):
    if not shutil.which("ufw"):
        return
    status = ctx.root("ufw", "status", check=False) or ""
    if not status.startswith("Status: active"):
        return
    for port in (6443, 10250, 10256, 8472, ctx.cfg.JOIN_PORT):
        protocol = "udp" if port == 8472 else "tcp"
        if ctx.root("ufw", "allow", "from", ctx.cfg.OVERLAY_SUBNET, "to", "any", "port",
                    str(port), "proto", protocol, check=False) is None:
            ctx.rt.log(f"WARN: ufw allow {port}/{protocol} failed")


def resolv_conf(ctx):
    configured = ctx.cfg.KUBELET_RESOLV_CONF
    if configured == "none":
        return ""
    if configured:
        if not ctx.has(configured, "-r"):
            raise ValueError("KUBELET_RESOLV_CONF is not readable")
        return configured
    stub = r"^\s*nameserver\s+127\.0\.0\.53(?:\s|$)"
    real = Path("/run/systemd/resolve/resolv.conf")
    if re.search(stub, Path("/etc/resolv.conf").read_text(), re.M) and real.is_file():
        if not re.search(stub, real.read_text(), re.M):
            return str(real)
    return ""


def prepare(ctx):
    kernel(ctx)
    install_packages(ctx)
    resolve_images(ctx)
    containerd(ctx)
    firewall(ctx)
    ctx.ip = ctx.rt.wait("overlay IP", ctx.cfg.WAIT_NETWORK_SECONDS, lambda: network.overlay_ip(
        network.interfaces(ctx.rt.run), ctx.cfg.OVERLAY_SUBNET, ctx.cfg.NODE_IP), 2)
    ctx.rt.log(f"overlay IP={ctx.ip}")
