"""Prepare a single development VM using the template's network and apt sources."""
from pathlib import Path
import platform
import sys
from tempfile import TemporaryDirectory

from common import packages
from common.context import labels, number, read_labels
from common.launch import settings
from common.runtime import Runtime, entry


def check_tools(rt, workspace):
    rt.run("git", "--version")
    with TemporaryDirectory(dir=workspace) as tmp:
        work = Path(tmp)
        (work / "probe.c").write_text("int main(void) { return 0; }\n")
        rt.run("make", "-C", work, "probe")
        rt.run(work / "probe")
        rt.run("python3", "-m", "venv", work / "venv", timeout=60)
        rt.run(work / "venv/bin/python", "-m", "pip", "--version")


def main():
    meta = labels(read_labels())
    if meta.get("nodes") != "1" or meta.get("vm") != "true":
        raise ValueError("expected a single development VM with vm=true")
    release = platform.freedesktop_os_release()
    if release.get("ID") != "ubuntu" or release.get("VERSION_ID") != "24.04":
        raise RuntimeError("requires Ubuntu 24.04")

    cfg = settings("vm")
    logfile = Path.home() / "polar-vm.log"
    rt = Runtime(number(cfg, "GLOBAL_BUDGET_SECONDS", 300, 86400), logfile)
    packages.apt(rt, logfile, number(cfg, "TIMEOUT_APT_UPDATE", 1, 86400), strict=True)
    packages.apt(rt, logfile, number(cfg, "TIMEOUT_APT_INSTALL", 1, 86400),
                 "ca-certificates", "git", "curl", "rsync", "tmux", "vim",
                 "build-essential", "pkg-config", "python3-venv")

    workspace = Path.home() / "src"
    workspace.mkdir(exist_ok=True)
    check_tools(rt, workspace)
    rt.log(f"Development VM ready, workspace: {workspace}")


if __name__ == "__main__":
    sys.exit(entry(main))
