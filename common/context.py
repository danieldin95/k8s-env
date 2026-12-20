"""Guest metadata is data, not a shell environment."""
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_LABEL = "lightstar.io/cluster-environment"


def labels(text):
    result = {}
    for line in text.splitlines():
        if not line:
            continue
        key, sep, value = line.partition("=")
        if not sep or not key or key in result:
            raise ValueError("invalid or duplicate label in /etc/polar")
        result[key] = value
    if ENV_LABEL in result and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", result[ENV_LABEL]):
        raise ValueError("invalid ENV name")
    return result


def read_labels():
    return Path(os.environ.get("POLAR_FILE", "/etc/polar")).read_text(encoding="utf-8")


def number(env, name, minimum, maximum):
    value = env.get(name, "")
    if not re.fullmatch("[0-9]+", value) or not minimum <= int(value) <= maximum:
        raise ValueError(f"{name} must be an integer in [{minimum}, {maximum}]")
    return int(value)


def manifest(name):
    path = (ROOT / name).resolve()
    if Path(name).is_absolute() or ROOT not in path.parents or not path.is_file():
        raise ValueError(f"missing or invalid repository manifest: {name}")
    return path
