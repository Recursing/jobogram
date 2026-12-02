"""Configure the candidate and optional maintainer through local environment variables."""

import os


def candidate_id() -> int:
    return int(os.environ.get("TELEGRAM_CANDIDATE_ID") or "-1")


def maintainer_id() -> int:
    return int(os.environ.get("TELEGRAM_MAINTAINER_ID") or "-2")
