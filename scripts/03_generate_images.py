"""Generate one image for every approved prompt.

Each image costs money, so progress is saved to pod.db as it happens:

  1. The generator's URL is saved as soon as the image exists. If anything
     after that fails, the next run resumes from it and does not pay again.
  2. The background is removed and the image enlarged for print, locally and
     for free. The ImgBB URL is saved as soon as that upload succeeds.
  3. Gemini scores print-readiness. An image scoring at or below
     AUTO_REJECT_IMAGE_MAX_SCORE is rejected; the rest stay 'unreviewed'.

One failing image does not stop the others. The script exits non-zero only
when every image failed.
"""
import json
import os
import sys
import time
from pathlib import Path

import fal_client
import requests
from dotenv import load_dotenv

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT))
from src import db
from src.config import image_reject_max_score
from src.gemini_client import generate_json
from src.print_prep import CannotPrepare, prepare

load_dotenv()

DB_PATH = os.environ.get("POD_DB_PATH", "pod.db")
UPLOAD_ATTEMPTS = 3
# Stop paying for new images once hosting looks down.
MAX_HOSTING_FAILURES_IN_A_ROW = 2

SCREEN_PROMPT = """You are quality-controlling AI-generated t-shirt graphics for an Etsy print-on-demand shop.
The intended design prompt was:

{prompt}

Score this image for print-readiness. Heavily penalize: garbled/misspelled text, text that differs from the quoted slogan in the prompt, gradients or photographic textures (must be flat screen-print style), artwork touching the canvas edges, muddy low-contrast art, or a non-white background.

Return ONLY a JSON object: {{"score": <0-10 number>, "issues": ["short issue", ...]}} — an empty issues list if the design is clean."""


class HostingError(RuntimeError):
    """The image exists but could not be downloaded or uploaded."""


def describe_error(e: Exception) -> str:
    """Short reason. Never includes the request URL, which carries the ImgBB key."""
    response = getattr(e, "response", None)
    status = getattr(response, "status_code", None)
    if status is not None:
        return f"{type(e).__name__} (HTTP {status})"
    if isinstance(e, requests.RequestException):
        return type(e).__name__
    return f"{type(e).__name__}: {e}"[:300]


def generate_image(prompt: str) -> str:
    result = fal_client.run(
        "fal-ai/ideogram/v3",
        arguments={
            "prompt": (
                f"Bold screen print graphic for apparel, flat illustration, "
                f"{prompt}, "
                f"isolated on pure white background, high contrast, "
                f"no gradients, no shadows, no photography, no 3D"
            ),
            "aspect_ratio": "1:1",
            "style": "DESIGN",
            "rendering_speed": "QUALITY",
        }
    )
    return result["images"][0]["url"]


def save_locally(image_url: str, filename: str) -> Path:
    response = requests.get(image_url, timeout=60)
    response.raise_for_status()
    local_path = Path("images") / filename
    local_path.write_bytes(response.content)
    print(f"  Saved locally: {local_path}")
    return local_path


def make_print_file(local_path: Path) -> Path:
    """Transparent, print-size copy. Falls back to the original, which the
    quality checks then block, so a paid image is never lost."""
    try:
        data = prepare(local_path.read_bytes())
    except (CannotPrepare, OSError) as e:
        print(f"::warning::Could not remove the background: {describe_error(e)}")
        return local_path
    print_path = local_path.with_name(f"{local_path.stem}_print.png")
    print_path.write_bytes(data)
    return print_path


def upload_to_imgbb(local_path: Path) -> str:
    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        try:
            with open(local_path, "rb") as f:
                response = requests.post(
                    "https://api.imgbb.com/1/upload",
                    params={"key": os.environ["IMGBB_API_KEY"]},
                    files={"image": f},
                    timeout=120,
                )
            response.raise_for_status()
            url = response.json()["data"]["url"]
            print(f"  Uploaded to ImgBB: {url}")
            return url
        except (requests.RequestException, ValueError, KeyError) as e:
            if attempt == UPLOAD_ATTEMPTS:
                raise HostingError(f"ImgBB upload failed, {describe_error(e)}") from None
            time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def screen_image(gemini, local_path: Path, prompt_text: str) -> tuple[float | None, str | None]:
    """Return (score, feedback), or (None, None) if the image could not be scored."""
    if gemini is None:
        return None, None
    try:
        result = generate_json(
            gemini,
            SCREEN_PROMPT.format(prompt=prompt_text),
            image_bytes=local_path.read_bytes(),
            temperature=0.2,
        )
        issues = result.get("issues") or []
        return float(result["score"]), "; ".join(str(i) for i in issues) or "clean"
    except Exception as e:
        print(f"  AI screen failed (leaving unreviewed): {describe_error(e)}")
        return None, None


def process(conn, gemini, row) -> dict:
    lineage_id = row["lineage_id"]
    prompt_text = row["prompt_text"] or ""

    source_url = row["generated_image_url"]
    if source_url:
        print("  Resuming an image that was already paid for.")
    else:
        source_url = generate_image(prompt_text)
        db.lineage_upsert(conn, lineage_id, generated_image_url=source_url)

    try:
        local_path = save_locally(source_url, f"{lineage_id}.png")
    except requests.RequestException as e:
        if getattr(e.response, "status_code", None) in (404, 410):
            # The generator has deleted it. Only a new image can help.
            db.lineage_upsert(conn, lineage_id, generated_image_url=None)
        raise HostingError(f"image download failed, {describe_error(e)}") from None

    image_url = upload_to_imgbb(make_print_file(local_path))
    db.lineage_upsert(conn, lineage_id, image_url=image_url)

    score, feedback = screen_image(gemini, local_path, prompt_text)
    status = "unreviewed"
    if score is not None:
        if score <= image_reject_max_score():
            status = "rejected"
        db.lineage_upsert(conn, lineage_id, ai_score=score, ai_feedback=feedback)
        print(f"  AI screen: {score}/10 ({feedback})")
    db.lineage_set_image_status(conn, lineage_id, status)
    print(f"  Updated lineage {lineage_id[:8]} → image_status={status}")
    return {
        "lineage_id": lineage_id,
        "category": row["category"],
        "prompt": prompt_text,
        "local_path": str(local_path),
        "imgbb_url": image_url,
        "ai_score": score,
        "ai_feedback": feedback,
        "image_status": status,
    }


def write_context(count: int, detail: str, items: list[dict]) -> None:
    Path("notify_context.json").write_text(
        json.dumps({"count": count, "stage": "images", "detail": detail, "items": items}),
        encoding="utf-8",
    )


def main() -> None:
    missing = [k for k in ("FAL_KEY", "IMGBB_API_KEY") if not os.environ.get(k)]
    if missing:
        raise SystemExit(f"Set {' and '.join(missing)}")

    conn = db.connect(DB_PATH)
    db.run_migrations(conn)
    pending = db.lineage_pending_for_stage(conn, "image_gen")
    if not pending:
        print("No prompts approved for image generation. Approve prompts in the local app first.")
        write_context(0, "No approved prompts found — nothing to generate.", [])
        conn.close()
        return

    gemini = None
    if os.environ.get("GEMINI_API_KEY"):
        from google import genai
        gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    Path("images").mkdir(exist_ok=True)
    results: list[dict] = []
    failed = hosting_failures = 0
    for i, row in enumerate(pending, 1):
        print(f"\n[{i}/{len(pending)}] {(row['prompt_text'] or '')[:80]}...")
        try:
            results.append(process(conn, gemini, row))
            hosting_failures = 0
        except Exception as e:
            failed += 1
            # "::warning::" shows up on the GitHub Actions run page.
            print(f"::warning::Image for {row['lineage_id'][:8]} failed: {describe_error(e)}")
            hosting_failures = hosting_failures + 1 if isinstance(e, HostingError) else 0
            if hosting_failures == MAX_HOSTING_FAILURES_IN_A_ROW:
                print("Image hosting keeps failing. Stopping before paying for more images.")
                break
    conn.close()

    Path("images/results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")

    rejected = sum(r["image_status"] == "rejected" for r in results)
    waiting = len(pending) - len(results)
    detail = f"{len(results)} images generated."
    if rejected:
        detail += f" The quality screen rejected {rejected}."
    if waiting:
        detail += f" {waiting} not finished; the next run picks them up."
    write_context(len(results) - rejected, detail, [
        {"lineage_id": r["lineage_id"], "category": r["category"],
         "prompt": r["prompt"], "image_url": r["imgbb_url"],
         "ai_score": r["ai_score"], "ai_feedback": r["ai_feedback"],
         "image_status": r["image_status"]}
        for r in results
    ])
    print(f"\nDone. {detail}")
    if failed and not results:
        raise SystemExit("No image could be finished.")


if __name__ == "__main__":
    main()
