"""Exercise the service profiles without touching systemd or the network."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import io
import json
from pathlib import Path
import queue
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ceph import bootstrap as ceph
from common.context import ENV_LABEL
from common.guest import topology
from common.launch import settings
from common.peers import distribute, identity, receive
from common.runtime import Runtime
from harbor import bootstrap as harbor
from redis import bootstrap as redis


def member(name, index=1):
    return topology(name, f"{ENV_LABEL}=lab\nnodes=3\n{name}=true\nindex={index}", "10.80.0.0/24")


class Services(unittest.TestCase):
    def test_topology(self):
        for name in ("ceph", "redis", "harbor"):
            spec = json.loads((ROOT / f"env.{name}.json").read_text())
            network, = spec["networks"]
            for i, vm in enumerate(spec["members"], 1):
                labels = {**vm["labels"], ENV_LABEL: spec["name"], "nodes": len(spec["members"])}
                text = "\n".join(f"{k}={v}" for k, v in labels.items())
                node = topology(name, text, network["prefix"])
                self.assertEqual(node.name, vm["name"])
                self.assertEqual(node.index, i)
                self.assertEqual(node.ip, network["prefix"].split(".0/")[0]+f".{i+1}")
                for bad in (text.replace("index=", "id="), text+"\nworker=true",
                            text+"\nindex=1", text.replace("nodes=", "nodes=9")):
                    with self.assertRaises(ValueError):
                        topology(name, bad, network["prefix"])
                with self.assertRaises(ValueError):
                    topology(name, text, "0.0.0.0/0")

    def test_enrollment(self):
        self.assertEqual(identity(member("redis"), 3), ["lab", "redis", 3])
        sock = Mock()
        sock.makefile.return_value = io.BytesIO(b'"incomplete"')
        with self.assertRaises(ValueError):
            receive(sock)

    def test_private_distribution(self):
        class LocalRuntime(Runtime):
            # macOS lacks GNU timeout. Keep a Python deadline for openssl.
            def run(self, *cmd, sensitive):
                subprocess.run(cmd, check=True, capture_output=True, timeout=self.remaining(10))

        incoming = queue.Queue()

        def connect(address, timeout, source_address):
            server, client = socket.socketpair()
            incoming.put((server, source_address))
            return client

        listener = Mock()
        listener.accept.side_effect = lambda: incoming.get(timeout=12)
        generate = Mock(return_value={"cluster": "test"})
        # The hosts are simulated, but the TLS handshake and replies are real.
        with tempfile.TemporaryDirectory() as tmp:
            original = tempfile.TemporaryDirectory
            with patch("common.peers.tempfile.TemporaryDirectory", side_effect=lambda dir: original(dir=tmp)), \
                    patch("socket.create_server", return_value=closing(listener)), \
                    patch("socket.create_connection", connect), ThreadPoolExecutor(3) as pool:
                tasks = [pool.submit(distribute, LocalRuntime(20), member("ceph", i),
                                     {"ENROLL_PORT": "18083"}, generate) for i in range(1, 4)]
                for task in tasks:
                    self.assertEqual(task.result(timeout=25), {"cluster": "test"})
            generate.assert_called_once()
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_redis(self):
        ips = member("redis").ips
        for i, ip in enumerate(ips, 1):
            files = redis.configs(member("redis", i), "dummy")
            self.assertIn(f"bind 127.0.0.1 {ip}", files["redis"])
            self.assertIn("masterauth dummy", files["redis"])
            self.assertEqual("replicaof " in files["redis"], i != 1)
            self.assertIn("sentinel monitor polar 10.80.0.2 6379 2", files["sentinel"])
            self.assertIn("requirepass dummy", files["sentinel"])

        def cli(ip, port, cmd, sub, *args):
            if port == 6379:
                if ip == ips[0]:
                    return "role:master\r\nconnected_slaves:2"
                return f"role:slave\r\nmaster_host:{ips[0]}\r\nmaster_link_status:up"
            return quorum if sub == "ckquorum" else f"{ips[0]}\n6379"
        quorum = "OK 3 usable Sentinels."
        self.assertTrue(redis.ready(cli, ips))
        quorum = "OK 2 usable Sentinels."
        self.assertFalse(redis.ready(cli, ips))

    def test_ceph_disk(self):
        spec = json.loads((ROOT / "env.ceph.json").read_text())
        minimum = int(settings("ceph")["OSD_MIN_SIZE_GIB"])
        for vm in spec["members"]:
            disk, = vm.get("dataDisks", spec["dataDisks"])
            self.assertGreaterEqual(disk["sizeGiB"], minimum)
        root = dict(name="vda", serial=None, type="disk", children=[{"mountpoints": ["/"]}])
        data = dict(name="vdb", serial="polar-data-1", type="disk", size=8 * 2**30,
                    ro=False, mountpoints=[None], fstype=None, pttype=None)
        self.assertEqual(ceph.data_disk([root, data], "vdb", 8), data["size"])
        for bad in ([], [root], [data, data], [dict(data, type="part")], [dict(data, ro=True)],
                    [dict(data, size=2**30)], [dict(data, mountpoints=["/"])],
                    [dict(data, fstype="ceph_bluestore")], [dict(data, pttype="gpt")],
                    [dict(data, children=[{"name": "vdb1"}])], [dict(data, serial="other")]):
            with self.subTest(devices=bad), self.assertRaises(RuntimeError):
                ceph.data_disk(bad, "vdb", 8)
        with self.assertRaises(RuntimeError):
            ceph.data_disk([root, data], "vda", 8)

    def test_ceph_disk_must_be_blank_before_mkfs(self):
        rt = Mock()
        expected = Path("/dev/vdb"), 8 * 2**30
        rt.ok.return_value = False
        with patch.object(ceph, "check_disk", return_value=expected), self.assertRaises(RuntimeError):
            ceph.osd(rt, 8, expected)
        rt.ok.assert_called_once_with("cmp", "-s", "-n", expected[1], expected[0],
                                      "/dev/zero", timeout=300)
        rt.run.assert_not_called()

    def test_ceph_osd_uses_stable_block_link(self):
        rt = Mock()
        rt.run.side_effect = lambda *args, **kwargs: "2" if args[0] == "ceph" else "test"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            path = path.resolve()
            target = path / "vdb"
            target.touch()
            alias = path / "virtio-polar-data-1"
            alias.symlink_to(target)
            expected = target, 8 * 2**30
            with patch.object(ceph, "DISK", alias), patch.object(ceph, "write"), \
                    patch.object(ceph, "directory", return_value=path), \
                    patch.object(ceph, "check_disk", return_value=expected), \
                    patch.object(Path, "is_block_device", return_value=True):
                ceph.osd(rt, 8, expected)
            self.assertEqual((path / "block").readlink(), alias)
            rt.service.assert_called_once_with("enable", "--now", "ceph-osd@2", timeout=90)

    def test_ceph(self):
        cfg = ceph.config("a5619352-4960-4384-beae-ccc8aaca8e0f", member("ceph").ips,
                          "10.80.0.0/24")
        self.assertNotIn("/dev/", cfg)
        self.assertIn("bluestore block create = false", cfg)
        self.assertNotIn("bluestore block size", cfg)
        self.assertIn("osd pool default size = 3", cfg)
        state = dict(quorum_names=["ceph3", "ceph1", "ceph2"],
                     mgrmap=dict(available=True, standbys=[{}, {}]),
                     osdmap=dict(num_osds=3, num_up_osds=3, num_in_osds=3),
                     health=dict(status="HEALTH_OK"),
                     pgmap=dict(num_pgs=9, pgs_by_state=[dict(state_name="active+clean", count=9)]))
        self.assertTrue(ceph.healthy(state))
        state["mgrmap"] = dict(available=True, num_standbys=2)
        self.assertTrue(ceph.healthy(state))
        state["mgrmap"]["num_standbys"] = 1
        self.assertFalse(ceph.members_ready(state))
        state["mgrmap"]["num_standbys"] = 2
        state["pgmap"]["num_pgs"] = 10
        self.assertFalse(ceph.healthy(state))
        state["osdmap"]["num_up_osds"] = 2
        self.assertFalse(ceph.members_ready(state))

    def test_download(self):
        class Transfer:
            def limit(self, _):
                return nullcontext()

            def run(self, *args, **kwargs):
                if "-H" in args:
                    return "https://release-assets.githubusercontent.com/test"
                first, last = map(int, args[args.index("-r")+1].split("-"))
                path = args[args.index("-o")+1]
                path.write_bytes(bytes([first // (8 * 2**20)]) * (last - first + 1))
                return self.code

        transfer = Transfer()
        cfg = {"HARBOR_ASSET_ID": "1", "HARBOR_BYTES": str(8 * 2**20 + 5)}
        with tempfile.TemporaryDirectory() as tmp, patch.object(harbor, "ROOT", Path(tmp)):
            archive = Path(tmp) / "bundle"
            transfer.code = "206"
            harbor.download(transfer, cfg, archive)
            self.assertEqual(archive.stat().st_size, int(cfg["HARBOR_BYTES"]))
            self.assertEqual(archive.read_bytes()[-6:], bytes([0, 1, 1, 1, 1, 1]))
            transfer.code = "200"
            with self.assertRaises(ValueError):
                harbor.download(transfer, cfg, archive)

    def test_harbor(self):
        ip = "10.81.0.2"
        template = ("hostname: old\nhttps:\n  certificate: old\n  private_key: old\n"
                    "harbor_admin_password: old\ndatabase:\n  password: old\ndata_volume: old")
        result = harbor.render(template, ip, "admin-test", "database-test")
        self.assertNotIn("old", result)
        self.assertIn("  password: database-test", result)
        with self.assertRaises(ValueError):
            harbor.render(template+"\nhostname: duplicate", ip, "a", "b")
        ports = harbor.private_ports("      - 80:8080\n      - 443:8443\n", ip)
        self.assertEqual(ports.count(ip+":"), 2)
        with self.assertRaises(ValueError):
            harbor.private_ports("      - 80:8080", ip)


if __name__ == "__main__":
    unittest.main()
