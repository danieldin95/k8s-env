"""The only process that emits the PolarStar success marker."""
import os
import re
import subprocess

from .context import ROOT, number
from .runtime import log


def settings(profile):
    # Preserve config.env quoting and Bash defaults. Only export named settings,
    # never parse /etc/polar as executable code.
    profiles = ("k8s", profile) if profile == "ovn" else (profile,)
    files = [ROOT / name / "config.env" for name in profiles]
    names = sorted({name for path in files for name in
                    re.findall(r"^([A-Z][A-Z0-9_]*)=", path.read_text(), re.M)})
    script = """
        set -eu
        while [[ $1 != -- ]]; do source "$1" >/dev/null; shift; done
        shift
        for name; do printf '%s\\0' "${!name}"; done
    """
    raw = subprocess.run(["bash", "-c", script, "config", *files, "--", *names],
                         stdout=subprocess.PIPE, check=True, timeout=10).stdout
    values = raw.decode().split("\0")[:-1]
    if len(names) != len(values):
        raise ValueError("invalid config.env")
    return dict(zip(names, values))


def launch(profile):
    try:
        os.chdir(ROOT)
        cfg = settings(profile)
        seconds = number(cfg, "GLOBAL_BUDGET_SECONDS", 300, 86400)
        args = ["timeout", "-k", "30", str(seconds), "/usr/bin/python3",
                "-EsB", "-m", profile + ".bootstrap"]
        if profile in {"postgresql", "redis", "harbor", "ceph"} and os.geteuid():
            args[:0] = ["sudo", "-n"]
        if profile == "postgresql":
            args.extend(cfg[k] for k in ("OVERLAY_SUBNET", "OVERLAY_MTU", "ENROLL_PORT",
                                          "UBUNTU_MIRROR", "GLOBAL_BUDGET_SECONDS"))
        if profile == "ovn":
            cfg["K8S_BOOTSTRAP_DEFER_RESULT"] = "1"
        rc = subprocess.run(args, env={**os.environ, **cfg}, timeout=seconds + 40).returncode
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        log(f"{profile} launch failed ({type(exc).__name__})")
        return 1
    if rc:
        return rc if rc > 0 else 128 - rc
    if profile != "k8s" or os.environ.get("K8S_BOOTSTRAP_DEFER_RESULT") != "1":
        print("automation_RESULT rc=0", flush=True)
    return 0
