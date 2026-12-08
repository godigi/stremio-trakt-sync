"""Module entrypoint for `python3 -m stremio_trakt_sync`."""

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
