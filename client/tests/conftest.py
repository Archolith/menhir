"""Let the client tests run from a source checkout as well as from an installed package.

Menhir's own test run collects ``client/tests`` too, without installing the client.
"""

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
