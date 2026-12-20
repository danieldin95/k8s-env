"""Compose in-VM OVS, the shared kubeadm bootstrap and OVN workloads."""
import json
import os
import re
import subprocess
import sys
from types import SimpleNamespace

from common.context import manifest, number
from common.runtime import entry, redact
from k8s.bootstrap import bootstrap, cluster
from k8s.k8s_env import DNS_LABEL_RE
from . import ovs


def config(env, home):
    names = ("OVN_NAMESPACE", "OVN_CONTROLLER_DAEMONSET", "OVN_BRIDGE", "OVN_EXTERNAL_BRIDGE",
             "OVS_APT_PACKAGE")
    for name in names:
        if not DNS_LABEL_RE.fullmatch(env.get(name, "")):
            raise ValueError(f"invalid {name}")
    return SimpleNamespace(
        namespace=env["OVN_NAMESPACE"], daemonset=env["OVN_CONTROLLER_DAEMONSET"],
        bridge=env["OVN_BRIDGE"], external=env["OVN_EXTERNAL_BRIDGE"],
        package=env["OVS_APT_PACKAGE"], mirror=env.get("UBUNTU_MIRROR", ""),
        manifest=manifest(env.get("OVN_MANIFESTS", "")), logs=home / "ovn-logs",
        rollout=number(env, "OVN_ROLLOUT_TIMEOUT_SECONDS", 60, 86400),
        chassis=number(env, "OVN_CHASSIS_WAIT_SECONDS", 30, 86400),
    )


def chassis_ready(ctx, ovn):
    ns = ("-n", ovn.namespace)
    pod = ctx.kube(*ns, "get", "pods", "-l", "component=ovn-controller",
                   "-o", "jsonpath={.items[0].metadata.name}", check=False)
    if not pod:
        return False
    db = f"--db=tcp:ovn-ovsdb-sb.{ovn.namespace}.svc.cluster.local:6642"
    out = ctx.kube(*ns, "exec", pod, "--", "ovn-sbctl", db, "show", check=False)
    if not out:
        return False
    chassis = set(re.findall(r"^Chassis[ \t]+(\S+)", out, re.M))
    ctx.rt.log(f"OVN chassis: {len(chassis)}/{ctx.nodes}")
    if len(chassis) < ctx.nodes:
        return False
    (ovn.logs / "ovn-sbctl-show.txt").write_text(redact(out) + "\n")
    return True


def deploy(ctx, ovn):
    output = ovn.logs / "run.log"
    ns = ("-n", ovn.namespace)
    nodes = json.loads(ctx.kube("get", "nodes", "-o", "json"))["items"]
    if len(nodes) < ctx.nodes:
        raise RuntimeError("not enough Kubernetes nodes to deploy OVN")
    for node in nodes:
        ctx.kube("label", "node", node["metadata"]["name"], "openstack-network-node=enabled",
                 "openvswitch=enabled", "--overwrite", output=output)
    namespace = ctx.kube("create", "namespace", ovn.namespace, "--dry-run=client", "-o", "yaml")
    ctx.kube("apply", "-f", "-", data=namespace.encode(), output=output)
    ctx.kube(*ns, "apply", "-f", ovn.manifest, output=output)
    for resource in ("statefulset/ovn-ovsdb-nb", "statefulset/ovn-ovsdb-sb",
                     "deployment/ovn-northd", "daemonset/" + ovn.daemonset):
        ctx.rt.log(f"waiting for {resource}")
        ctx.kube(*ns, "rollout", "status", resource, f"--timeout={ovn.rollout}s",
                 timeout=ovn.rollout + 30, request_timeout=ovn.rollout + 15, output=output)
    ctx.rt.wait("OVN chassis registration", ovn.chassis, lambda: chassis_ready(ctx, ovn), 5)
    ctx.kube(*ns, "get", "pods", "-o", "wide", output=output, check=False)


def diagnostics(ctx, ovn):
    path = ovn.logs / "ovn-diagnostics.txt"
    for command in (["get", "pods", "-o", "wide"], ["get", "events", "--sort-by=.lastTimestamp"],
                    ["ovs-vsctl", "show"]):
        try:
            if command[0] == "ovs-vsctl":
                ctx.root(*command, output=path, timeout=10, check=False)
            elif ctx.role == "master" and ctx.kubeconfig.is_file():
                ctx.kube("-n", ovn.namespace, *command, output=path, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            continue


def main():
    with cluster() as ctx:
        ovn = config(os.environ, ctx.home)
        ovn.logs.mkdir(exist_ok=True, mode=0o700)
        ovn.logs.chmod(0o700)
        output = ovn.logs / "run.log"
        output.write_text("")
        try:
            ctx.rt.logfile = output
            ovs.install(ctx, ovn)
            ctx.rt.logfile = ctx.logs / "run.log"
            bootstrap(ctx)
            ctx.rt.logfile = output
            if ctx.role == "master":
                deploy(ctx, ovn)
            ctx.rt.log("OVN profile completed")
        except BaseException:
            diagnostics(ctx, ovn)
            raise


if __name__ == "__main__":
    sys.exit(entry(main))
