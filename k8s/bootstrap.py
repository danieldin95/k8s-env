"""Shared kubeadm workflow. Only the outer launcher reports success."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import sys
import tempfile

from common.context import read_labels
from common.runtime import Runtime, entry
from . import diagnostics, host, master, worker
from .context import Cluster, config, member


@contextmanager
def cluster():
    home = Path(os.environ.get("HOME", ""))
    if not home.is_absolute() or home == Path("/"):
        raise ValueError("HOME must be an absolute path other than /")
    hostname = socket.gethostname()
    role, env, nodes = member(hostname, read_labels())
    cfg = config(os.environ)
    logs = home / "k8s-env-logs"
    logs.mkdir(exist_ok=True, mode=0o700)
    logs.chmod(0o700)
    for filename in ("run.log", "apt.log"):
        (logs / filename).write_text("")
    rt = Runtime(cfg.GLOBAL_BUDGET_SECONDS, logs / "run.log")
    rt.log(f"ENV={env} role={role} hostname={hostname} expected_nodes={nodes}")
    with tempfile.TemporaryDirectory(prefix="k8s-env-run-", dir=home) as work:
        ctx = Cluster(rt, cfg, home, Path(work), hostname, role, env, nodes)
        try:
            host.prerequisites(ctx)
            yield ctx
        except BaseException:
            diagnostics.collect(ctx, failed=True)
            rt.log(f"bootstrap failed; logs: {logs}")
            raise


def bootstrap(ctx):
    host.prepare(ctx)
    if ctx.role == "master":
        master.bootstrap(ctx)
    else:
        worker.bootstrap(ctx)
    diagnostics.collect(ctx)
    ctx.rt.log(f"Kubernetes ready on {ctx.hostname}")


def main():
    with cluster() as ctx:
        bootstrap(ctx)


if __name__ == "__main__":
    sys.exit(entry(main))
