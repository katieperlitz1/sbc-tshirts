"""
Stage 2: Extract flat t-shirt designs from Pinterest pin images using Gemini.

Sends each raw shirt image to Gemini 2.0 Flash (image generation enabled) with a prompt
to isolate the printed design and render it on a solid white background. The returned
image is saved as a high-quality JPEG in the output directory.

CLI — single image (good for testing):
    python -m sbc.stage2_design_extractor --image path/to/shirt.jpg

CLI — whole folder:
    python -m sbc.stage2_design_extractor --input downloads/query/raw/ --output downloads/query/flat/

Requires:
    GEMINI_API_KEY environment variable (or .env file)
    pip install google-genai Pillow python-dotenv
"""

import io
import logging
import os
import sys
import argparse
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image

load_dotenv()

log = logging.getLogger(__name__)

# gemini-2.0-flash-exp supports both image input and image output (editing)
GEMINI_MODEL = "gemini-2.5-flash-image"

EXTRACTION_PROMPT = (
    "This image shows a t-shirt. Extract only the printed graphic or text design from "
    "the front of the shirt — not the shirt fabric, not any model wearing it, not the "
    "background. Render the extracted design centered on a clean solid white background "
    "as a product design file ready for print-on-demand. Preserve all colors, text, "
    "illustrations, and proportions exactly as they appear on the shirt. "
    "Output only the flat design image."
)

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}

MIME_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def _build_client() -> genai.Client:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print(
            "ERROR: GEMINI_API_KEY is not set.\n"
            "Get a free key at https://aistudio.google.com/apikey\n"
            "Then either export it: export GEMINI_API_KEY=your_key\n"
            "Or add it to a .env file in the project root.",
            file=sys.stderr,
        )
        sys.exit(1)
    return genai.Client(api_key=api_key)


def extract_design(image_path: Path, output_path: Path, client: genai.Client) -> bool:
    """
    Send one shirt image to Gemini and save the returned flat design to output_path.
    Returns True on success, False if Gemini returned no image.
    """
    suffix = image_path.suffix.lower()
    mime_type = MIME_MAP.get(suffix, "image/jpeg")

    log.info("Sending %s to Gemini …", image_path.name)
    image_bytes = image_path.read_bytes()

    try:
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=[
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                EXTRACTION_PROMPT,
            ],
            config=types.GenerateContentConfig(
                response_modalities=["IMAGE", "TEXT"],
            ),
        )
    except Exception as exc:
        log.error("Gemini API error for %s: %s", image_path.name, exc)
        return False

    # Walk response parts looking for an image
    try:
        parts = response.candidates[0].content.parts
    except (IndexError, AttributeError):
        log.warning("Empty response from Gemini for %s", image_path.name)
        return False

    for part in parts:
        if part.inline_data and part.inline_data.mime_type.startswith("image/"):
            img = Image.open(io.BytesIO(part.inline_data.data)).convert("RGB")
            output_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(output_path, "JPEG", quality=95)
            log.info("Saved → %s", output_path)
            return True

    # No image in response — log whatever text Gemini returned to help debug
    text_parts = [p.text for p in parts if hasattr(p, "text") and p.text]
    snippet = " | ".join(text_parts)[:300] if text_parts else "(no text)"
    log.warning(
        "Gemini returned no image for %s. Response text: %s", image_path.name, snippet
    )
    return False


def process_folder(
    input_dir: Path, output_dir: Path, client: genai.Client
) -> dict[str, int]:
    """Process every image in input_dir and write flat designs to output_dir."""
    images = sorted(p for p in input_dir.iterdir() if p.suffix.lower() in IMAGE_EXTENSIONS)

    if not images:
        log.warning("No images found in %s", input_dir)
        return {"total": 0, "success": 0, "failed": 0, "skipped": 0}

    output_dir.mkdir(parents=True, exist_ok=True)
    results = {"total": len(images), "success": 0, "failed": 0, "skipped": 0}

    for img_path in images:
        out_path = output_dir / (img_path.stem + "_flat.jpg")

        if out_path.exists():
            log.info("Skipping %s — already extracted", img_path.name)
            results["skipped"] += 1
            results["success"] += 1
            continue

        if extract_design(img_path, out_path, client):
            results["success"] += 1
        else:
            results["failed"] += 1

    return results


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stage 2 — Extract flat t-shirt designs via Gemini"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--image", type=Path, help="Single image to process (for testing)")
    group.add_argument("--input", type=Path, help="Folder of raw Pinterest images")
    parser.add_argument(
        "--output",
        type=Path,
        help="Output folder (default: <input>/../flat/ or <image_dir>/flat/)",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Debug logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%H:%M:%S",
    )

    client = _build_client()

    if args.image:
        image_path = args.image.resolve()
        if not image_path.exists():
            print(f"ERROR: File not found: {image_path}", file=sys.stderr)
            sys.exit(1)

        output_dir = args.output.resolve() if args.output else image_path.parent / "flat"
        out_path = output_dir / (image_path.stem + "_flat.jpg")

        print(f"Input : {image_path}")
        print(f"Output: {out_path}")

        ok = extract_design(image_path, out_path, client)
        if ok:
            print(f"\nDone. Flat design saved to: {out_path}")
        else:
            print("\nFailed — Gemini did not return an image. See logs above.", file=sys.stderr)
            sys.exit(1)

    else:
        input_dir = args.input.resolve()
        if not input_dir.exists():
            print(f"ERROR: Directory not found: {input_dir}", file=sys.stderr)
            sys.exit(1)

        output_dir = args.output.resolve() if args.output else input_dir.parent / "flat"

        print(f"Input : {input_dir}")
        print(f"Output: {output_dir}")
        print()

        results = process_folder(input_dir, output_dir, client)
        print(
            f"\nDone. {results['success']}/{results['total']} succeeded "
            f"({results['skipped']} already existed, {results['failed']} failed)"
        )
        if results["failed"]:
            sys.exit(1)


if __name__ == "__main__":
    main()
