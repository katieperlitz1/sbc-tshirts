import os
import requests
from pathlib import Path

# ===== CONFIG =====
API_URL = "https://api.nanobanana.com/v1/generate"  # replace with real endpoint
API_KEY = "YOUR_API_KEY"  # replace
INPUT_FOLDER = "input_images"
OUTPUT_FOLDER = "output_images"

PROMPT = "Recreate these images exactly as they are with a resolution of 300 DPI"

# ===== SETUP =====
Path(OUTPUT_FOLDER).mkdir(exist_ok=True)

headers = {
    "Authorization": f"Bearer {API_KEY}"
}

# ===== PROCESS IMAGES =====
for image_path in Path(INPUT_FOLDER).glob("*"):
    if image_path.suffix.lower() not in [".png", ".jpg", ".jpeg", ".webp"]:
        continue

    print(f"Processing: {image_path.name}")

    with open(image_path, "rb") as f:
        files = {
            "image": f
        }

        data = {
            "prompt": PROMPT
        }

        response = requests.post(
            API_URL,
            headers=headers,
            files=files,
            data=data
        )

    if response.status_code != 200:
        print(f"Error: {response.text}")
        continue

    # ===== HANDLE RESPONSE =====
    # Case 1: API returns direct image
    if "image" in response.headers.get("Content-Type", ""):
        output_path = Path(OUTPUT_FOLDER) / f"generated_{image_path.name}"
        with open(output_path, "wb") as out:
            out.write(response.content)

    # Case 2: API returns JSON with image URL or base64
    else:
        result = response.json()

        # If URL
        if "image_url" in result:
            img_data = requests.get(result["image_url"]).content
            output_path = Path(OUTPUT_FOLDER) / f"generated_{image_path.name}"
            with open(output_path, "wb") as out:
                out.write(img_data)

        # If base64
        elif "image_base64" in result:
            import base64
            img_data = base64.b64decode(result["image_base64"])
            output_path = Path(OUTPUT_FOLDER) / f"generated_{image_path.name}"
            with open(output_path, "wb") as out:
                out.write(img_data)

        else:
            print("Unknown response format")

print("Done.")
