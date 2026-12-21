"""Run the real profile launchers against stub executables, never against a guest."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from common.launch import settings
from common.runtime import Runtime
from common.network import overlay_ip
from k8s.context import config

SAMPLES = {"k8s": "env.json", **{name: f"env.{name}.json"
                                for name in ("ovn", "postgresql", "redis", "harbor", "ceph", "vm")}}


class Common(unittest.TestCase):
    def test_samples(self):
        readme = (ROOT / "README.md").read_text()
        for name, sample in SAMPLES.items():
            data = json.loads((ROOT / sample).read_text())
            cfg = settings(name)
            entry = data["project"]["postCreate"]
            self.assertEqual(entry, f"{name}/auto")
            values = [entry, data["name"]]
            if name == "vm":
                self.assertFalse(data.get("networks"))
                self.assertEqual(len(data["members"]), 1)
                self.assertNotIn("OVERLAY_SUBNET", cfg)
            else:
                network = data["networks"][0]
                self.assertEqual(network["prefix"], cfg["OVERLAY_SUBNET"])
                self.assertEqual(network["mtu"], int(cfg["OVERLAY_MTU"]))
                values.extend([network["name"], network["prefix"]])
            for value in values:
                self.assertIn("`" + value + "`", readme)
            self.assertNotIn("sshKeys", data)
            if name in ("k8s", "ovn"):
                self.assertEqual(config(cfg).CNI, "flannel")

    def test_default_usage(self):
        result = subprocess.run(["bash", ".star/auto/30-case.sh"], cwd=ROOT, timeout=5,
                                text=True, capture_output=True, check=True)
        self.assertIn("未部署集群", result.stdout)
        self.assertNotIn("automation_RESULT", result.stdout)
        sections = result.stdout.strip().split("\n\n")
        for name, sample in SAMPLES.items():
            data = json.loads((ROOT / sample).read_text())
            section, = [s for s in sections if data["project"]["postCreate"] in s]
            self.assertIn(sample, section, name)
            for network in data.get("networks", []):
                for value in (network["name"], network["prefix"], str(network["vni"])):
                    self.assertIn(value, section, name)
                self.assertIn(f'MTU {network["mtu"]}', result.stdout)
            for member in data["members"]:
                labels = ", ".join(f"{k}={v}" for k, v in member["labels"].items())
                self.assertIn(f'{member["name"]}  {labels}', section)

    def test_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            for program in ("sudo", "timeout"):
                path = Path(tmp) / program
                path.write_text("""#!/bin/sh
case "$*" in
  *"-m $PROFILE.bootstrap"*) ;;
  *) exit 45 ;;
esac
if [ "$PROFILE" = ovn ]; then
  [ "$K8S_BOOTSTRAP_DEFER_RESULT" = 1 ] || exit 46
fi
exit "$TEST_RC"
""")
                path.chmod(0o700)
            for profile in SAMPLES:
                for compat, rc, defer in ((False, 0, 0), (True, 0, 0), (False, 0, 1),
                                          (False, 1, 0), (False, 124, 0)):
                    with self.subTest(profile=profile, compat=compat, rc=rc, defer=defer):
                        env = dict(os.environ, PATH=tmp+":"+os.environ["PATH"], PROFILE=profile,
                                   TEST_RC=str(rc), K8S_BOOTSTRAP_DEFER_RESULT=str(defer))
                        args = (["bash", ROOT / profile / "auto.sh"] if compat else
                                [ROOT / profile / "auto"])
                        r = subprocess.run(args, env=env, cwd=tmp, timeout=8,
                                           text=True, capture_output=True)
                        self.assertEqual(r.returncode, rc, r.stderr)
                        silent = rc or (profile == "k8s" and defer)
                        self.assertEqual(r.stdout, "" if silent else "automation_RESULT rc=0\n")

    @patch("common.runtime.os.geteuid", return_value=1000)
    @patch("common.runtime.subprocess.run")
    def test_root_timeout_and_logs(self, run, uid):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.log"
            rt = Runtime(60, path)
            data = ("abc123." + "0"*16).encode()
            run.return_value = subprocess.CompletedProcess([], 0, data, data)
            rt.run("example", timeout=10, root=True, output=path)
            self.assertEqual(run.call_args.args[0], ["sudo", "-n", "timeout", "-k", "5",
                                                     "10.000", "example"])
            self.assertTrue(path.read_text() == "<redacted-token>"*2)
            rt.run("example", sensitive=True, output=path)
            self.assertTrue(path.read_text() == "<redacted-token>"*2)
            with rt.limit(0), self.assertRaises(TimeoutError):
                rt.run("example")
            self.assertEqual(run.call_count, 2)

    def test_overlay(self):
        prefix = "10.78.0.0/24"
        nic = [{"addr_info": [{"family": "inet", "prefixlen": 24, "local": ip}
                              for ip in ["192.168.1.10", "10.78.0.3", "10.78.0.4"]]}]
        self.assertIsNone(overlay_ip([], prefix))
        self.assertEqual(overlay_ip(nic, prefix, "10.78.0.3"), "10.78.0.3")
        with self.assertRaises(ValueError):
            overlay_ip(nic, prefix)


if __name__ == "__main__":
    unittest.main()
