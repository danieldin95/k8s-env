"""Three native Ceph MON/MGR/OSD members. Use the first blank PolarStar data disk on each VM."""
import json
from pathlib import Path
import re
import secrets
import shutil
import sys
import tempfile
import uuid

from common.context import number
from common.guest import prepare, write
from common.peers import distribute
from common.runtime import entry, log

CONF = Path("/etc/ceph")
DATA = Path("/var/lib/ceph")
POOL = "polar"
SERIAL = "polar-data-1"
DISK = Path("/dev/disk/by-id") / f"virtio-{SERIAL}"
RULE = Path("/etc/udev/rules.d/99-polar-ceph.rules")


def data_disk(devices, target, minimum):
    # A whole disk with children may contain partitions, LVM or an encrypted root.
    matches = [d for d in devices if d.get("serial") == SERIAL]
    if len(matches) != 1:
        raise RuntimeError(f"expected one {SERIAL} disk, check Create Env data disks")
    disk = matches[0]
    if (not re.fullmatch(r"vd[a-z]+", target) or disk["name"] != target
            or disk["type"] != "disk" or disk["ro"] or disk.get("children")
            or disk["fstype"] or disk["pttype"] or any(disk["mountpoints"] or [])):
        raise RuntimeError("OSD requires an unused writable whole virtio data disk")
    if disk["size"] < minimum * 2**30:
        raise RuntimeError(f"OSD data disk must be at least {minimum} GiB")
    return disk["size"]


def check_disk(rt, minimum):
    rt.run("udevadm", "settle", "--timeout=15")
    devices = json.loads(rt.run("lsblk", "--json", "--bytes", "--output",
                                "NAME,TYPE,SERIAL,SIZE,RO,FSTYPE,PTTYPE,MOUNTPOINTS"))
    target = DISK.resolve()
    size = data_disk(devices["blockdevices"], target.name, minimum)
    if not target.is_block_device() or target.parent != Path("/dev"):
        raise RuntimeError(f"expected a block device at {DISK}")
    if any((Path("/sys/class/block") / target.name / "holders").iterdir()):
        raise RuntimeError("OSD disk in use")
    return target, size


def verify_blank(rt, target, size):
    # A previous raw OSD or other unformatted data can be invisible to lsblk.
    # Refuse anything other than a new zero-filled disk. Never wipe a disk.
    if not rt.ok("cmp", "-s", "-n", size, target, "/dev/zero", timeout=300):
        raise RuntimeError("OSD disk is not blank or could not be verified")
    log(f"verified blank data disk {DISK} ({target}, {size} bytes)")


def addresses(ips):
    return [f"[v2:{ip}:3300,v1:{ip}:6789]" for ip in ips]


def config(fsid, ips, prefix):
    return f"""[global]
fsid = {uuid.UUID(fsid)}
mon initial members = ceph1,ceph2,ceph3
mon host = {','.join(addresses(ips))}
public network = {prefix}
cluster network = {prefix}
auth cluster required = cephx
auth service required = cephx
auth client required = cephx
ms cluster mode = secure
ms service mode = secure
ms client mode = secure
osd pool default size = 3
osd pool default min size = 2
osd crush chooseleaf type = 1

[osd]
osd objectstore = bluestore
osd memory target = 1073741824
bluestore block create = false
"""


def generate(rt):
    with tempfile.TemporaryDirectory(dir="/run") as tmp:
        mon, admin = Path(tmp)/"mon", Path(tmp)/"admin"
        rt.run("ceph-authtool", mon, "-C", "-g", "-n", "mon.", "--cap", "mon", "allow *",
               sensitive=True)
        rt.run("ceph-authtool", admin, "-C", "-g", "-n", "client.admin",
               "--cap", "mon", "allow *", "--cap", "mgr", "allow *",
               "--cap", "osd", "allow *", "--cap", "mds", "allow *", sensitive=True)
        rt.run("ceph-authtool", mon, "--import-keyring", admin, sensitive=True)
        return {"fsid": str(uuid.uuid4()), "mon": mon.read_text(), "admin": admin.read_text()}


def directory(role, name):
    path = DATA / role / f"ceph-{name}"
    path.mkdir(mode=0o700)
    shutil.chown(path, user="ceph", group="ceph")
    return path


def monitor(rt, node, cfg, keys):
    write(CONF/"ceph.conf", config(keys["fsid"], node.ips, cfg["OVERLAY_SUBNET"]),
          mode=0o644)
    write(CONF/"ceph.client.admin.keyring", keys["admin"])
    path = directory("mon", node.name)
    # ceph-mon --mkfs may return 0 without initializing a non-empty data directory.
    with tempfile.TemporaryDirectory(dir="/run") as tmp:
        shutil.chown(tmp, user="ceph", group="ceph")
        keyring, monmap = Path(tmp)/"initial.keys", Path(tmp)/"initial.map"
        write(keyring, keys["mon"], "ceph")
        args = []
        for i, addr in enumerate(addresses(node.ips), 1):
            args.extend(["--addv", f"ceph{i}", addr])
        rt.run("monmaptool", "--create", "--enable-all-features", "--fsid", keys["fsid"],
               *args, monmap)
        shutil.chown(monmap, user="ceph", group="ceph")
        rt.run("runuser", "-u", "ceph", "--", "ceph-mon", "--mkfs", "-i", node.name,
               "--keyring", keyring, "--monmap", monmap, timeout=90, sensitive=True)
    if not (path / "store.db").is_dir() or not (path / "keyring").is_file():
        raise RuntimeError("ceph-mon did not initialize its data directory")
    rt.service("enable", "--now", f"ceph-mon@{node.name}", timeout=90)


def manager(rt, name):
    path = directory("mgr", name)
    keys = rt.run("ceph", "auth", "get-or-create", f"mgr.{name}", "mon", "allow profile mgr",
                  "osd", "allow *", "mds", "allow *", sensitive=True)
    write(path/"keyring", keys+"\n", "ceph")
    rt.service("enable", "--now", f"ceph-mgr@{name}", timeout=90)


def osd(rt, minimum, expected):
    # Enrollment can take minutes. Recheck the device before provisioning.
    target, size = check_disk(rt, minimum)
    if (target, size) != expected:
        raise RuntimeError("OSD disk changed during bootstrap")
    verify_blank(rt, target, size)
    # Reapply permissions on reboot, even if kernel device names change.
    write(RULE, 'SUBSYSTEM=="block", ENV{DEVTYPE}=="disk", KERNEL=="vd*", '
          f'ENV{{ID_SERIAL}}=="{SERIAL}", OWNER="ceph", GROUP="ceph", MODE="0600"\n',
          mode=0o644)
    rt.run("udevadm", "control", "--reload-rules")
    rt.run("udevadm", "trigger", "--settle", "--action=change", target)
    rt.run("runuser", "-u", "ceph", "--", "test", "-w", DISK)
    device = str(uuid.uuid4())
    key = rt.run("ceph-authtool", "--gen-print-key", sensitive=True)
    index = str(int(rt.run("ceph", "osd", "new", device, "-i", "-",
                           data=json.dumps({"cephx_secret": key}).encode(), sensitive=True)))
    path = directory("osd", index)
    write(path/"keyring", f"[osd.{index}]\n\tkey = {key}\n", "ceph")
    block = path / "block"
    block.symlink_to(DISK)
    rt.run("runuser", "-u", "ceph", "--", "ceph-osd", "-i", index, "--mkfs",
           "--osd-uuid", device, timeout=300, sensitive=True)
    if not block.is_symlink() or block.resolve(strict=True) != target or not block.is_block_device():
        raise RuntimeError("unexpected BlueStore device")
    rt.service("enable", "--now", f"ceph-osd@{index}", timeout=90)


def members_ready(status):
    osds = status.get("osdmap", {})
    mgr = status.get("mgrmap", {})
    return (sorted(status.get("quorum_names", [])) == ["ceph1", "ceph2", "ceph3"]
            and mgr.get("available") and mgr.get("num_standbys", len(mgr.get("standbys", []))) == 2
            and all(osds.get(field) == 3 for field in ("num_osds", "num_up_osds", "num_in_osds")))


def healthy(status):
    pg = status.get("pgmap", {})
    return (members_ready(status) and status.get("health", {}).get("status") == "HEALTH_OK"
            and pg.get("num_pgs", 0) > 0 and pg.get("pgs_by_state") == [
                {"state_name": "active+clean", "count": pg["num_pgs"]}])


def verify(rt, node, status):
    rt.wait("3 MON, 3 MGR and 3 OSD up/in", 600, lambda: members_ready(status()))
    if node.index == 1:
        rt.run("ceph", "osd", "pool", "create", POOL, "8", timeout=90)
        rt.run("ceph", "osd", "pool", "application", "enable", POOL, "rbd", timeout=90)
        rt.run("rbd", "pool", "init", POOL, timeout=120)

    def pool_ready():
        pool = json.loads(rt.run("ceph", "osd", "pool", "get", POOL, "size", "-f", "json"))
        return pool.get("size") == 3 and healthy(status())

    rt.wait("three replicas and active+clean PGs", 480, pool_ready)
    obj = "polar-probe-" + secrets.token_hex(12)
    payload = secrets.token_bytes(4096)
    cmd = ["rados", "-p", POOL]
    rt.run(*cmd, "put", obj, "-", data=payload, timeout=45)
    try:
        if rt.run(*cmd, "get", obj, "-", binary=True, timeout=45) != payload:
            raise RuntimeError("RADOS object mismatch")
        mapping = json.loads(rt.run("ceph", "osd", "map", POOL, obj, "-f", "json"))
        if len(set(mapping["acting"])) != 3:
            raise RuntimeError("object not mapped to three OSDs")
    finally:
        rt.run(*cmd, "rm", obj, timeout=45)
    log("Ceph HEALTH_OK, three replicas and RADOS round trip verified")


def main():
    rt, node, cfg = prepare("ceph", [DATA, CONF, RULE],
                            ["ceph-mon", "ceph-mgr", "ceph-osd", "ceph-common", "diffutils"])
    minimum = number(cfg, "OSD_MIN_SIZE_GIB", 5, 16384)
    expected = check_disk(rt, minimum)
    keys = distribute(rt, node, cfg, lambda: generate(rt))
    monitor(rt, node, cfg, keys)

    def status():
        return json.loads(rt.run("ceph", "status", "-f", "json", timeout=15))

    rt.wait("MON quorum", 300, lambda: len(status().get("quorum_names", [])) == 3)
    if node.index == 1:
        rt.run("ceph", "config", "set", "mon", "auth_allow_insecure_global_id_reclaim", "false")
    manager(rt, node.name)
    osd(rt, minimum, expected)
    verify(rt, node, status)


if __name__ == "__main__":
    sys.exit(entry(main))
