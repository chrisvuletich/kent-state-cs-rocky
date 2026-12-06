"""Make shared Rocky policies importable from the standalone Granite service."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
