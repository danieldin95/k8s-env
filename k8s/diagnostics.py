"""Best-effort, bounded snapshots. Never read kubeconfig, keys, or join files."""
import subprocess

from common.runtime import redact


def snapshot(ctx, failed=False):
    path = ctx.logs / ("diagnostics.txt" if failed else f"summary-{ctx.role}.txt")
    commands = [
        "systemctl is-active containerd kubelet", "systemctl is-enabled containerd kubelet",
        "cat /var/lib/kubelet/kubeadm-flags.env", "cat /run/flannel/subnet.env",
        "ip -4 -o addr show", "ip route show",
    ]
    if failed:
        commands.extend([
            "systemctl status containerd kubelet --no-pager -l -n 20",
            "journalctl -u containerd -u kubelet --no-pager -n 200",
            "crictl version", "crictl pods", "crictl ps -a", "crictl images",
            "df -h /", "free -m", "cat /etc/resolv.conf", "ls -la /etc/kubernetes",
            "ls -la /etc/cni/net.d", "ip -d link show flannel.1", "ss -ltnup",
            "sysctl net.ipv4.ip_forward net.bridge.bridge-nf-call-iptables",
        ])
    if ctx.role == "master" and ctx.kubeconfig.is_file():
        commands += ["kubectl get nodes -o wide", "kubectl -n kube-system get pods -o wide",
                     "kubectl -n kube-flannel get pods -o wide"]
        if failed:
            commands += ["kubectl get events -A --sort-by=.lastTimestamp",
                         "kubectl -n kube-flannel logs daemonset/kube-flannel --all-containers --tail=80",
                         "kubectl -n kube-system logs -l k8s-app=kube-dns --tail=80"]

    with path.open("w") as f, ctx.rt.limit(90 if failed else 25):
        print(f"role={ctx.role} environment={ctx.environment} hostname={ctx.hostname} "
              f"ip={ctx.ip} version={ctx.version} pause={ctx.pause}", file=f)
        for command in commands:
            print(f"\n### {command}", file=f)
            args = command.split()
            try:
                if args[0] == "kubectl":
                    out = ctx.kube(*args[1:], timeout=10, check=False)
                else:
                    out = ctx.root(*args, timeout=10, check=False)
            except (OSError, subprocess.SubprocessError):
                out = None
            if command == "cat /run/flannel/subnet.env":
                if out is None:
                    out = "Flannel subnet.env not available at summary time"
                elif f"FLANNEL_MTU={ctx.cfg.OVERLAY_MTU - 50}" not in out.splitlines():
                    ctx.rt.log("WARN: unexpected Flannel MTU")
            print(redact(out or "unavailable"), file=f)


def collect(ctx, failed=False):
    try:
        snapshot(ctx, failed)
    except (OSError, subprocess.SubprocessError):
        ctx.rt.log("WARN: could not finish diagnostic snapshot")
