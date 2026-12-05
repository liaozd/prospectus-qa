"""Management command line: ``python -m prospectus_qa <command>``."""

from __future__ import annotations

from prospectus_qa.cli import manage_main

if __name__ == "__main__":
    raise SystemExit(manage_main())
