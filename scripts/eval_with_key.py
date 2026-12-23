"""Stands between eval.sh and `python -m eval` until eval reads the pipe itself
(contracts/requests/ops.md). A variable set here, after the start, is not shown by `ps`."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from contracts.config import ENV_ANTHROPIC_KEY
from dealfinder.ops.keys import take_keys
from eval.__main__ import main

if __name__ == "__main__":
    os.environ[ENV_ANTHROPIC_KEY] = take_keys()[1]
    sys.exit(main(sys.argv[1:]))
