"""Environment settings for the weekly pipeline.

There is deliberately no switch that skips a human check: ideas and finished
products are approved one by one in the dashboard (see src/db.py).

  AUTO_REJECT_IMAGE_MAX_SCORE  score at or below which an automatic image screen
                               may reject a design. It can only reject.
"""
from __future__ import annotations

import os


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def image_reject_max_score() -> float:
    """AI score at/below which an image is auto-rejected (always on when
    scoring runs — a 2/10 garbled render never needs human eyes)."""
    return env_float("AUTO_REJECT_IMAGE_MAX_SCORE", 3.0)
