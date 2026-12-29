"""Which AI model each step uses. Every step is a setting; blank means default.

  MODEL_RESEARCH  themes, searches, concepts and ranking   (Gemini)
  MODEL_PROMPTS   the image prompts for check 1              (Gemini)
  MODEL_COPY      Etsy title, description and tags         (Gemini)
  MODEL_VISION    scoring designs and reading their text   (Gemini)
  MODEL_IMAGE     the designs, through FAL.ai              (see IMAGE_MODELS)

Chosen December 2026. Gemini 4 Carbon is paid only: it needs billing on the
Google project behind GEMINI_API_KEY.
"""
from __future__ import annotations

import os
import re
from typing import Any, Callable

TEXT_DEFAULT = "gemini-4-carbon"
DEFAULTS = {
    "research": TEXT_DEFAULT,
    "prompts": TEXT_DEFAULT,
    "copy": TEXT_DEFAULT,
    "vision": TEXT_DEFAULT,
    "image": "ideogram/v4.6",
}


def model_for(step: str) -> str:
    model = os.environ.get(f"MODEL_{step.upper()}", "").strip() or DEFAULTS[step]
    if step == "image":
        if model not in IMAGE_MODELS:
            raise SystemExit(f"MODEL_IMAGE={model} is not supported. "
                             f"Choose one of: {', '.join(IMAGE_MODELS)}")
    elif not model.startswith("gemini-"):
        raise SystemExit(f"MODEL_{step.upper()}={model} is not supported. Choose a Gemini model.")
    return model


# ── images ────────────────────────────────────────────────────────────────────

def _art_direction(prompt: str, background: str) -> str:
    """The approved prompts ask for a white background, whatever the model."""
    prompt = re.sub(r"\b(?:pure |plain |solid )?white background\b", background, prompt,
                    flags=re.IGNORECASE)
    return (f"Bold screen print graphic for apparel, flat illustration, "
            f"{prompt}, "
            f"isolated on {background}, high contrast, readable on a white shirt, "
            f"no gradients, no shadows, no photography, no 3D")


def _ideogram_4_6(prompt: str) -> dict:
    """Draws the transparent background itself, at full print size."""
    return {
        "prompt": _art_direction(prompt, "transparent background"),
        "image_size": {"width": 4096, "height": 4096},
        "quality": "high",
        "background": "transparent",
        # Expansion rewrites the prompt, and this wording was approved in check 1.
        "enable_prompt_expansion": False,
    }


def _gpt_image_2_6(prompt: str) -> dict:
    """White background, removed by src/print_prep.py: its own transparent
    output leaves much of the artwork see-through."""
    return {
        "prompt": _art_direction(prompt, "pure white background"),
        "image_size": {"width": 2880, "height": 2880},   # its largest square
        "quality": "high",
        "background": "opaque",
        "output_format": "png",
    }


def _ideogram_3(prompt: str) -> dict:
    return {
        "prompt": _art_direction(prompt, "pure white background"),
        "aspect_ratio": "1:1",
        "style": "DESIGN",
        "rendering_speed": "QUALITY",
    }


# FAL.ai model → its arguments. Each model takes different ones.
IMAGE_MODELS: dict[str, Callable[[str], dict[str, Any]]] = {
    "ideogram/v4.6": _ideogram_4_6,
    "openai/gpt-image-2.6/sunburst/text-to-image": _gpt_image_2_6,
    "fal-ai/ideogram/v3": _ideogram_3,
}
