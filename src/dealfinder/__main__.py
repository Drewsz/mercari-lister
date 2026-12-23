"""`python -m dealfinder`. Normally started by scripts/start.sh, which loads the keys."""

import sys

from dealfinder.ops import main

if __name__ == "__main__":
    sys.exit(main())
