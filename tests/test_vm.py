"""Offline development VM checks. Never invoke apt or guest commands."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vm import bootstrap


class DevelopmentVM(unittest.TestCase):
    @patch("vm.bootstrap.packages.apt")
    def test_reject_wrong_members_before_install(self, apt):
        for text in ("nodes=2\nvm=true", "nodes=1", "nodes=1\nvm=false"):
            with patch.object(bootstrap, "read_labels", return_value=text), self.assertRaises(ValueError):
                bootstrap.main()
        apt.assert_not_called()

    @patch("vm.bootstrap.Runtime.run")
    @patch("vm.bootstrap.platform.freedesktop_os_release", create=True)
    def test_bootstrap(self, release, run):
        spec = json.loads((ROOT / "env.vm.json").read_text())
        member, = spec["members"]
        labels = {**member["labels"], "nodes": "1"}
        text = "\n".join(f"{k}={v}" for k, v in labels.items())
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)), \
                patch.object(bootstrap, "read_labels", return_value=text):
            workspace = Path(tmp) / "src"
            workspace.mkdir()
            source = workspace / "existing.c"
            source.write_text("keep")

            release.return_value = {"ID": "ubuntu", "VERSION_ID": "22.04"}
            with self.assertRaises(RuntimeError):
                bootstrap.main()
            run.assert_not_called()

            release.return_value = {"ID": "ubuntu", "VERSION_ID": "24.04"}
            bootstrap.main()
            calls = run.call_args_list
            update, install = calls[:2]
            self.assertIn("--error-on=any", update.args)
            self.assertIn("build-essential", install.args)
            self.assertIn("python3-venv", install.args)
            self.assertTrue(all(c.kwargs["root"] for c in calls[:2]))
            self.assertFalse(any(c.kwargs.get("root") for c in calls[2:]))
            self.assertEqual([Path(c.args[0]).name for c in calls[2:]],
                             ["git", "make", "probe", "python3", "python"])
            self.assertEqual(calls[-1].args[1:], ("-m", "pip", "--version"))

            self.assertEqual(list(workspace.iterdir()), [source])
            self.assertEqual(source.read_text(), "keep")

            run.reset_mock()
            run.side_effect = subprocess.CalledProcessError(100, ["apt-get"])
            self.assertEqual(bootstrap.entry(bootstrap.main), 1)
            self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
