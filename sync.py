#!/usr/bin/env python3
"""Run t3-omniroute-sync from a clone without installing: python3 sync.py [command] [options]"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from t3_omniroute_sync.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
