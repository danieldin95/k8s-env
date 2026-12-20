#!/usr/bin/python3 -IB
"""PolarStar single-file entry point."""
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from common.launch import launch

    sys.exit(launch("postgresql"))
