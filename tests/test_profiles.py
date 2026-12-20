"""Offline profile tests. Every guest command and transport is mocked."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from common.launch import settings
from common.runtime import Runtime
from k8s import diagnostics, discovery, k8s_env, master, worker
from k8s.context import Cluster, config, member
from ovn import bootstrap as ovn


def fake_token(key):
    return key + "." + "0" * 16


def node(name, ready=True):
    return {"metadata": {"name": name}, "status": {"conditions": [
        {"type": "Ready", "status": str(ready)}]}}


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.env = settings("ovn")
        rt = Runtime(300)
        rt.run = Mock(side_effect=AssertionError("unexpected system command"))
        rt.log = Mock()
        self.ctx = Cluster(rt, config(self.env), self.home, self.home, "gpu-a",
                           "worker", "lab", 3, "10.78.0.3", "v1.38.0")
        self.ctx.logs.mkdir()


class Members(Fixture):
    def test_roles(self):
        suffix = "\nnodes=3\nlightstar.io/cluster-environment=lab"
        self.assertEqual(member("lab-worker", "master=true" + suffix), ("master", "lab", 3))
        text = "worker=true\nmaster=false\nnote=$(exit 1)" + suffix
        for name in ("lab-master", "gpu-a", "cpu-b"):
            self.assertEqual(member(name, text), ("worker", "lab", 3))
        for bad in ("nodes=3", "master=true", "worker=true nodes=1", "worker=true nodes=17",
                    "worker=true nodes=x", "worker=true master=true nodes=2",
                    "worker=true worker=true nodes=3", "worker=true nodes=3 nodes=2",
                    "worker=true nodes=3 lightstar.io/cluster-environment=../x"):
            with self.assertRaises(ValueError):
                member("lab-master", bad.replace(" ", "\n"))
        with self.assertRaises(ValueError):
            member("bad_NAME", text)

    def test_ready(self):
        self.ctx.hostname = "control"
        items = [node(name) for name in ("gpu-a", "control", "cpu-b")]
        for nodes in (items, items[:2], items[:2]+[node("cpu-b", False)],
                      [node("gpu-b"), items[0], items[2]]):
            self.ctx.kube = Mock(return_value=json.dumps({"items": nodes}))
            self.assertEqual(bool(master.ready_nodes(self.ctx)), nodes == items)

    def test_templates(self):
        ctx = self.ctx
        ctx.cfg.KUBELET_RESOLV_CONF = "none"
        text = master.init_config(ctx).read_text()
        self.assertIn('advertiseAddress: "10.78.0.3"', text)
        self.assertNotIn("{{", text)
        self.assertIn("fieldPath: status.hostIP", master.flannel(ctx).read_text())
        with self.assertRaises(ValueError):
            config(dict(self.env, OVERLAY_SUBNET=self.env["POD_CIDR"]))

    def test_worker_join_file(self):
        ctx = self.ctx
        data = dict(schema=1, environment="lab", apiServerEndpoint="10.78.0.2:6443",
                    token=fake_token("abc123"), caCertHashes=["sha256:" + "a"*64])

        def kubeadm(action, path, name, seconds):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertTrue('name: "gpu-a"' in path.read_text())
            self.assertTrue("{{" not in path.read_text())
            raise TimeoutError

        ctx.kubeadm = kubeadm
        with patch.object(discovery, "discover", return_value=data), self.assertRaises(TimeoutError):
            worker.join(ctx, 1)
        self.assertFalse((ctx.work / "kubeadm-join.yaml").exists())


class Bootstrap(Fixture):
    def test_token_formats(self):
        one, two = [json.dumps({"kind": "BootstrapToken", "token": fake_token(key)})
                    for key in ("abc123", "def456")]
        parse = k8s_env.token_ids
        for raw in ("", "[]", '{"items":[]}'):
            self.assertEqual(parse(raw), [])
        for raw in (one, '{"items":['+one+']}'):
            self.assertEqual(parse(raw), ["abc123"])
        for raw in (one+"\n"+two+"\n"+one, "["+one+","+two+"]"):
            self.assertEqual(parse(raw), ["abc123", "def456"])
        for raw in ("{}", "null", '{"items":false}', '{"token":"bad"}', one+"{", "["+one+",null]"):
            with self.assertRaises(ValueError):
                parse(raw)

    @patch("k8s.master.time.sleep")
    def test_cleanup(self, sleep):
        ctx = self.ctx
        one = json.dumps({"token": fake_token("abc123")})
        ctx.root = Mock(side_effect=[one, "", "", ""])
        master.clear_defaults(ctx)
        master.clear_defaults(ctx)
        self.assertEqual(ctx.root.call_args_list[1].args[2:4], ("delete", "abc123"))
        self.assertTrue(all(c.kwargs["sensitive"] for c in ctx.root.call_args_list))
        for outputs in ([one, "", one], [None]*3, [one, None]):
            ctx.root = Mock(side_effect=outputs)
            with self.assertRaises(RuntimeError):
                master.clear_defaults(ctx)

    def test_revoke_on_failure(self):
        ctx = self.ctx
        ctx.root = Mock(side_effect=[fake_token("abc123"), ""])
        with patch.object(master, "ca_digest", return_value="a"*64), \
                patch.object(discovery, "publish", side_effect=OSError), self.assertRaises(OSError):
            master.join_workers(ctx)
        self.assertEqual(ctx.root.call_args.args[2:4], ("delete", "abc123"))

    def test_flannel_summary(self):
        for status in (None, "FLANNEL_MTU=1400"):
            self.ctx.root = Mock(return_value=status)
            diagnostics.collect(self.ctx)
            summary = (self.ctx.logs / "summary-worker.txt").read_text()
            self.assertIn(status or "not available at summary time", summary)

    def test_worker_retry(self):
        ctx = self.ctx
        ctx.has = Mock(return_value=False)
        with patch.object(worker, "healthy", side_effect=[False, True, True]), \
                patch.object(worker, "reset") as reset, \
                patch.object(worker, "join", side_effect=[TimeoutError, None]) as join:
            worker.bootstrap(ctx)
            worker.bootstrap(ctx)
            reset.assert_called_once_with(ctx)
            self.assertEqual([c.args[1] for c in join.call_args_list], [1, 2])
        ctx.has.return_value = True
        with self.assertRaises(RuntimeError):
            worker.bootstrap(ctx)


class OVN(Fixture):
    def test_order(self):
        for role in ("master", "worker"):
            self.ctx.role = role
            steps = []
            with patch.dict(os.environ, self.env), patch.object(ovn, "cluster", return_value=nullcontext(self.ctx)), \
                    patch.object(ovn.ovs, "install", lambda *_: steps.append("ovs")), \
                    patch.object(ovn, "bootstrap", lambda *_: steps.append("k8s")), \
                    patch.object(ovn, "deploy", lambda *_: steps.append("ovn")):
                ovn.main()
            self.assertEqual(steps, ["ovs", "k8s"] + (["ovn"] if role == "master" else []))

    def test_chassis(self):
        cfg = ovn.config(self.env, self.home)
        cfg.logs.mkdir()
        for names in ("a b b", "a b c"):
            out = "\n".join("Chassis "+name for name in names.split())
            self.ctx.kube = Mock(side_effect=["pod", out])
            self.assertEqual(ovn.chassis_ready(self.ctx, cfg), names == "a b c")

    def test_deploy(self):
        ctx = self.ctx
        cfg = ovn.config(self.env, self.home)
        nodes = [node(name) for name in ("control", "gpu-a", "cpu-b")]
        ctx.kube = Mock(side_effect=lambda *args, **kw: json.dumps({"items": nodes})
                        if args[:2] == ("get", "nodes") else "")
        with patch.object(ovn, "chassis_ready", return_value=True):
            ovn.deploy(ctx, cfg)
        calls = [c.args for c in ctx.kube.call_args_list]
        self.assertEqual(sum("openvswitch=enabled" in c for c in calls), 3)
        self.assertEqual(sum("rollout" in c for c in calls), 4)
        self.assertTrue(any(cfg.manifest in c for c in calls))


if __name__ == "__main__":
    unittest.main()
