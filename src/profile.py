"""Read an optional candidate profile from a local Markdown file."""

import os
from pathlib import Path


def load_profile() -> str:
    path = os.environ.get("JOB_DIGEST_PROFILE")
    return Path(path).expanduser().read_text(encoding="utf-8") if path else ""
