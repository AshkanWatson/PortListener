"""Package entry point for the ``portlistener`` console script."""

from __future__ import annotations

import sys

from .cli import main


def run() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    sys.exit(main())
