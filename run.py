"""Assignment entry point.

Run as::

    python run.py --input questions.jsonl --output answers.jsonl
"""

from __future__ import annotations

import sys
from pathlib import Path

# Make the package importable from a plain `python run.py` even when it is not
# installed (for example before `uv sync`); dependencies must still be present.
_SRC = Path(__file__).resolve().parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from prospectus_qa.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
