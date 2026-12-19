"""Entry point for running the linters as a module."""

import sys

from lints import main

if __name__ == "__main__":
    sys.exit(main())
