"""Automatic Etsy policy and print quality checks, run before the final human check."""
from src.quality.service import (  # noqa: F401
    is_stale, products_to_check, publish_blockers, results, run_checks,
)
