"""Which AI model each step uses. Every step is a setting; blank means default.

  MODEL_RESEARCH  themes, searches, concepts and ranking   (Gemini)
  MODEL_PROMPTS   the image prompts for check 1              (Gemini)
  MODEL_COPY      Etsy title, description and tags         (Gemini)
  MODEL_VISION    reading the text in older designs        (Gemini)

Chosen December 2026. Gemini 4 Carbon is paid only: it needs billing on the
Google project behind GEMINI_API_KEY.
"""
from __future__ import annotations

import os

TEXT_DEFAULT = "gemini-4-carbon"
DEFAULTS = {
    "research": TEXT_DEFAULT,
    "prompts": TEXT_DEFAULT,
    "copy": TEXT_DEFAULT,
    "vision": TEXT_DEFAULT,
}


def model_for(step: str) -> str:
    model = os.environ.get(f"MODEL_{step.upper()}", "").strip() or DEFAULTS[step]
    if not model.startswith("gemini-"):
        raise SystemExit(f"MODEL_{step.upper()}={model} is not supported. Choose a Gemini model.")
    return model
