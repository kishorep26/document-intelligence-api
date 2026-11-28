"""Vercel entrypoint: the Python runtime loads the ASGI ``app`` from this file.

It puts ``src/`` on the import path (so it works whether or not the project itself is
installed) and builds the FastAPI app from environment variables. See docs/deploy.md.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from docai.api.app import create_app

app = create_app()
