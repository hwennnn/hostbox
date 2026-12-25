"""Run the hostbox CLI with python -m hostbox."""

import sys

from hostbox.cli.main import main

if __name__ == "__main__":
    sys.exit(main())
