"""Shared Gemini wrapper: JSON output, retries, and fallback to other models."""
from __future__ import annotations

import json
import time
from typing import Any

from google import genai
from google.genai import types as genai_types

# Tried in order when the chosen model can't answer. Both work without billing.
_FALLBACK_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]

# Quota used up, payment needed, no access, or no such model: waiting won't help.
_TRY_NEXT_MODEL = {402, 403, 404, 429}


def generate_json(
    client: genai.Client,
    prompt: str,
    *,
    model: str,
    schema: dict | None = None,
    temperature: float = 1.0,
    image_bytes: bytes | None = None,
    image_mime_type: str = "image/png",
) -> Any:
    """Call Gemini with JSON output. Get `model` from src.models.model_for.

    Pass image_bytes for multimodal calls (e.g. the 03 image pre-screen).
    Gemini 4 ignores temperature; the fallback models use it.
    """
    models_to_try = [model] + [m for m in _FALLBACK_MODELS if m != model]
    last_err: Exception | None = None

    contents: Any = prompt
    if image_bytes is not None:
        contents = [
            genai_types.Part.from_bytes(data=image_bytes, mime_type=image_mime_type),
            prompt,
        ]
    config = genai_types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=schema,
        temperature=temperature,
        thinking_config=genai_types.ThinkingConfig(thinking_level="HIGH"),
    )

    for m in models_to_try:
        for retry in range(3):
            try:
                response = client.models.generate_content(model=m, contents=contents, config=config)
                if m != model:
                    # "::warning::" shows up on the GitHub Actions run page.
                    print(f"::warning::{model} was not available, so {m} answered instead.")
                return json.loads(response.text)
            except genai.errors.APIError as e:
                last_err = e
                if e.code == 503:
                    wait = 15 * (retry + 1)
                    print(f"    Gemini 503 ({m}, attempt {retry+1}), retrying in {wait}s…")
                    time.sleep(wait)
                elif e.code in _TRY_NEXT_MODEL:
                    hint = " Is billing on for this Gemini key?" if e.code in (402, 403, 429) else ""
                    print(f"    Gemini refused {m} ({e.code} {e.status}), trying next model…{hint}")
                    break
                else:
                    raise

    raise RuntimeError(f"All Gemini models failed. Last error: {last_err}")
