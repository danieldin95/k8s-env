"""Single-control-plane bootstrap, including cleanup on failure and SIGTERM."""
import hashlib
from ipaddress import IPv4Network
import json
import os
import re
import shutil
import subprocess
import time

from . import discovery, host, k8s_env as helper
from .context import ADMIN


def flannel(ctx):
    c = ctx.cfg
    text = c.FLANNEL_MANIFEST.read_text()
    if c.FLANNEL_IMAGE_REPO:
        text = text.replace("ghcr.io/flannel-io", c.FLANNEL_IMAGE_REPO)
    if "name: FLANNELD_IFACE" not in text or "fieldPath: status.hostIP" not in text:
        raise ValueError("Flannel must use status.hostIP")
    if not re.search(rf'"MTU"\s*:\s*{c.OVERLAY_MTU}\b', text):
        ctx.rt.log("WARN: Flannel MTU differs from OVERLAY_MTU")
    if not re.search(rf'"Network"\s*:\s*"{re.escape(c.POD_CIDR)}"', text):
        ctx.rt.log("WARN: Flannel Network differs from POD_CIDR")
    path = ctx.work / "flannel.yaml"
    path.write_text(text)
    return path


def init_config(ctx):
    c = ctx.cfg
    resolv = host.resolv_conf(ctx)
    path = ctx.render("kubeadm-init.yaml", MASTER_IP=ctx.ip, MASTER_HOSTNAME=ctx.hostname,
                      K8S_VERSION=ctx.version, IMAGE_REPO=c.IMAGE_REPO, DNS_IMAGE_REPO=c.DNS_IMAGE_REPO,
                      POD_CIDR=c.POD_CIDR, SERVICE_CIDR=c.SERVICE_CIDR,
                      RESOLV_CONF_LINE="resolvConf: " + json.dumps(resolv) if resolv else "")
    shutil.copyfile(path, ctx.logs / path.name)
    return path


def token_command(ctx, *args, timeout=30, check=True):
    return ctx.root("kubeadm", "token", *args, "--kubeconfig", ADMIN,
                    timeout=timeout, check=check, sensitive=True)


def token_ids(ctx):
    for attempt in range(3):
        raw = token_command(ctx, "list", "-o", "json", check=False)
        if raw is not None:
            try:
                return helper.token_ids(raw)
            except ValueError:
                raise RuntimeError("invalid bootstrap token list") from None
        if attempt < 2:
            time.sleep(2)
    raise RuntimeError("bootstrap token list failed")


def clear_defaults(ctx):
    ids = token_ids(ctx)
    failed = [key for key in ids if token_command(ctx, "delete", key, check=False) is None]
    if failed or (ids and token_ids(ctx)):
        raise RuntimeError("default bootstrap tokens not cleared")


def revoke(ctx, key):
    for attempt in range(3):
        if token_command(ctx, "delete", key, check=False) is not None:
            ctx.rt.log("join token deleted")
            return
        if attempt < 2:
            time.sleep(1)
    ctx.rt.log("WARN: join token deletion failed; expiry governed by JOIN_TOKEN_TTL")


def ca_digest(ctx):
    public = ctx.root("openssl", "x509", "-pubkey", "-noout", "-in",
                      "/etc/kubernetes/pki/ca.crt", binary=True, sensitive=True)
    der = ctx.rt.run("openssl", "pkey", "-pubin", "-outform", "der", data=public, binary=True)
    if not der:
        raise RuntimeError("empty CA public key")
    return hashlib.sha256(der).hexdigest()


def ready_nodes(ctx):
    try:
        items = json.loads(ctx.kube("get", "nodes", "-o", "json", timeout=20))["items"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
        return None
    ready, summary = helper.nodes_ready(items, [ctx.hostname], ctx.nodes)
    if ready:
        ctx.rt.log(summary)
        return items


def join_workers(ctx):
    c = ctx.cfg
    digest = ca_digest(ctx)
    token = token_command(ctx, "create", "--ttl", c.JOIN_TOKEN_TTL, timeout=60)
    if not helper.TOKEN_RE.fullmatch(token):
        raise RuntimeError("unexpected bootstrap token format")
    try:
        # Leave time within the global deadline to revoke the credential.
        with ctx.rt.limit(c.WAIT_READY_SECONDS, reserve=20), discovery.publish(ctx, token, digest):
            nodes = ctx.rt.wait("all nodes Ready", c.WAIT_READY_SECONDS,
                                lambda: ready_nodes(ctx), c.READY_POLL_SECONDS)
            good, lines = helper.verify_nodes(nodes, IPv4Network(c.OVERLAY_SUBNET), ctx.hostname, ctx.ip)
            ctx.rt.log(("InternalIP: " if good else "WARN: InternalIP: ") + "; ".join(lines))
    finally:
        # The server is closed before we revoke the short-lived credential.
        try:
            revoke(ctx, token.split(".", 1)[0])
        except (OSError, subprocess.SubprocessError):
            ctx.rt.log("WARN: unable to confirm join token deletion")


def bootstrap(ctx):
    c = ctx.cfg
    manifest = flannel(ctx)
    config = init_config(ctx)
    if c.MASTER_IP and c.MASTER_IP != ctx.ip:
        ctx.rt.log("WARN: configured MASTER_IP differs from the local overlay IP")
    fresh = not ctx.has(ADMIN)
    if not fresh:
        ctx.rt.wait("existing control plane", 60, lambda: ctx.kube(
            "get", "--raw=/healthz", admin=True, timeout=15), 2)
    elif ctx.has("/etc/kubernetes/manifests", "-d") and ctx.root(
            "find", "/etc/kubernetes/manifests", "-maxdepth", "1", "-type", "f", "-name", "*.yaml"):
        raise RuntimeError("partial control plane detected; refusing to reset master")

    pending = fresh
    try:
        if fresh:
            ctx.rt.log("running kubeadm init")
            ctx.kubeadm("init", config, "kubeadm-init", ctx.rt.remaining(c.TIMEOUT_KUBEADM_INIT, 30))
        owner = ["-o", str(os.getuid()), "-g", str(os.getgid())]
        ctx.root("install", "-d", "-m", "700", *owner, ctx.kubeconfig.parent)
        ctx.root("install", "-m", "600", *owner, ADMIN, ctx.kubeconfig)
        ctx.rt.wait("API server", c.WAIT_APISERVER_SECONDS,
                    lambda: ctx.kube("get", "--raw=/healthz", timeout=15), 2)
        if fresh:
            clear_defaults(ctx)
            pending = False
    finally:
        if pending:
            try:
                if ctx.has(ADMIN) and ctx.kube("get", "--raw=/healthz", admin=True, timeout=10):
                    clear_defaults(ctx)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                ctx.rt.log("WARN: unable to confirm default token cleanup")
    ctx.kube("apply", "-f", manifest, timeout=c.TIMEOUT_CNI_APPLY, output=ctx.rt.logfile)
    join_workers(ctx)
