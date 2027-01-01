"""Package-level CLI entry point for `python3 -m cloudthrum`."""

from __future__ import annotations

from cloudthrum.app import main

if __name__ == "__main__":
    raise SystemExit(main())
