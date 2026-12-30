"""Environment settings for the weekly pipeline.

There is deliberately no switch that skips a human check: ideas and finished
products are approved one by one in the dashboard (see src/db.py).

  RESEARCH_USE_ETSY            let idea generation search Etsy and learn from
                               Etsy views and favorites. Off by default:
                               Etsy's Terms of Use, section 6(E), bar using
                               its data to prompt an AI without permission.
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


def research_uses_etsy() -> bool:
    return env_flag("RESEARCH_USE_ETSY")
