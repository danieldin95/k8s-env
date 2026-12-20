"""Install OVS directly on the VM, before Kubernetes."""
from pathlib import Path
import uuid

from common import packages


def install(ctx, ovn):
    rt = ctx.rt
    output = ovn.logs / "apt-ovs.log"
    packages.mirror(rt, ovn.mirror, backup=ovn.logs)
    packages.apt(rt, output, 300)
    packages.apt(rt, output, 900, ovn.package)
    rt.service("enable", "--now", "openvswitch-switch", output=output, check=False)

    def ready():
        return rt.ok("ovs-vsctl", "show", root=True, timeout=10)

    try:
        rt.wait("OVS", 90, ready, 2)
    except TimeoutError:
        rt.service("start", "ovsdb-server", "ovs-vswitchd", check=False)
        rt.wait("OVS daemons", 120, ready, 2)

    sid = ctx.root("ovs-vsctl", "--if-exists", "get", "Open_vSwitch", ".",
                   "external_ids:system-id").strip('"')
    if not sid or sid == "[]":
        path = Path("/etc/openvswitch/system-id.conf")
        sid = ctx.root("cat", path, check=False) or str(uuid.uuid4())
        if not ctx.has(path):
            ctx.install(path, sid + "\n")
        ctx.root("ovs-vsctl", "set", "Open_vSwitch", ".", "external_ids:system-id=" + sid)
    ctx.root("ovs-vsctl", "--may-exist", "add-br", ovn.bridge)
    # Let OVN negotiate OpenFlow 1.5 rather than forcing 1.3.
    ctx.root("ovs-vsctl", "clear", "bridge", ovn.bridge, "protocols")
    ctx.root("ovs-vsctl", "--may-exist", "add-br", ovn.external)
    (ovn.logs / "ovs-vsctl-show.txt").write_text(ctx.root("ovs-vsctl", "show") + "\n")
    rt.log(f"OVS ready: {ovn.bridge}, {ovn.external}")
