from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import requests


API_BASE_URL = "https://api.printify.com/v1"
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
DEFAULT_BLUEPRINT_ID = 145
DEFAULT_PRINT_PROVIDER_ID = 99
DEFAULT_PRICE_CENTS = 1999
DEFAULT_POSITION = "front"
DEFAULT_PLACEMENT_NAME = "full_chest"
DEFAULT_DEFAULT_COLOR = "White"
DEFAULT_DEFAULT_SIZE = "M"
DEFAULT_MAX_VARIANTS = 100
DEFAULT_PUBLISH_WAIT_TIMEOUT_SECONDS = 600
DEFAULT_PUBLISH_WAIT_INTERVAL_SECONDS = 10
DEFAULT_THEME_KEYWORDS = ["gen z humor", "internet culture", "viral trends"]
TARGET_TITLE_MIN_LENGTH = 120
TARGET_TITLE_MAX_LENGTH = 140
ETSY_TAG_LIMIT = 13
ETSY_TAG_MAX_LENGTH = 20
DEFAULT_SHORT_DESCRIPTIONS = [
    "A shirt for the chronically online.",
    "If your humor makes old people nervous, buy this shirt.",
    "For people whose brain is 80% memes.",
    "A tee for the deeply unserious.",
    "If your group chat is a war crime, this shirt is for you.",
    "A shirt for those not beating the brain-rot allegations.",
    "A shirt for people raised by the algorithm.",
    "A shirt for the mildly unwell.",
    "For people who communicate in reaction images.",
    "A shirt with strong cursed meme energy.",
    "For anyone too online to explain.",
    "If your personality is niche internet lore, buy this shirt.",
    "If your feed knows too much about you, this shirt is for you.",
    "For those who treat memes like a second language.",
    "A shirt for the algorithm's favorite mistake.",
]


def load_env_file(path: Path) -> None:
    if not path.exists():
        return

    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def parse_int_list(raw: str | None) -> list[int]:
    if not raw:
        return []

    values: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if part:
            values.append(int(part))
    return values


def env_int(name: str) -> int | None:
    value = os.getenv(name)
    return int(value) if value else None


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().casefold() in {"1", "true", "yes", "on"}


def parse_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def slug_to_title(path: Path) -> str:
    stem = re.sub(r"[_-]+", " ", path.stem)
    stem = re.sub(r"\s+", " ", stem).strip()
    return stem.title() if stem else path.stem


def join_title(prefix: str, image_title: str) -> str:
    if not prefix:
        return image_title
    separator = "" if prefix.endswith(" ") else " "
    return f"{prefix}{separator}{image_title}"


def variant_color_size(variant: dict[str, Any]) -> tuple[str, str]:
    options = variant.get("options", {})
    if isinstance(options, dict):
        return str(options.get("color", "")), str(options.get("size", ""))

    title = str(variant.get("title", ""))
    if " / " in title:
        color, size = title.rsplit(" / ", 1)
        return color, size
    return title, title


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def clean_design_text(text: str) -> str:
    text = normalize_whitespace(text.replace("|", " ").replace(",", " "))
    return text


def sanitize_tag(text: str) -> str:
    text = re.sub(r"[^a-zA-Z0-9\s]", "", text)
    text = normalize_whitespace(text.lower())
    return text[:ETSY_TAG_MAX_LENGTH].strip()


def dedupe_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for value in values:
        key = value.casefold()
        if not value or key in seen:
            continue
        seen.add(key)
        deduped.append(value)
    return deduped


def rotate_list(items: list[str], seed: int) -> list[str]:
    if not items:
        return []
    offset = seed % len(items)
    return items[offset:] + items[:offset]


def listing_seed(design_text: str, theme_keywords: list[str]) -> int:
    raw = "|".join([design_text] + theme_keywords)
    return int(hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8], 16)


def truncate_primary_phrase(primary_phrase: str, reserved_length: int) -> str:
    max_primary_length = max(20, TARGET_TITLE_MAX_LENGTH - reserved_length)
    return primary_phrase[:max_primary_length].rstrip(" -|,")


def generate_etsy_title(design_text: str, theme_keywords: list[str]) -> str:
    seed = listing_seed(design_text, theme_keywords)
    primary_phrase = clean_design_text(design_text)
    if not primary_phrase:
        primary_phrase = "Funny Meme"

    secondary_pool = [
        "Funny Meme Shirt",
        "Meme Graphic Tee",
        "Ironic Meme Shirt",
        "Sarcastic Graphic Tee",
    ]
    gen_z_pool = [
        "Gen Z Humor Tee",
        "Unhinged Gen Z Tee",
        "Internet Humor Tee",
        "Trendy Humor Shirt",
    ]
    viral_pool = [
        "Viral TikTok Shirt",
        "TikTok Meme Tee",
        "Viral Trend Shirt",
        "Chronically Online Tee",
    ]
    ironic_pool = [
        "Ironic Sarcastic Shirt",
        "Sarcastic Joke Tee",
        "Unhinged Humor Shirt",
        "Trendy Ironic Tee",
    ]
    gift_pool = [
        "Gag Gift",
        "Gift for Him Her",
        "Funny Gift Tee",
        "Novelty Gift Shirt",
    ]

    segments = [
        rotate_list(secondary_pool, seed)[0],
        rotate_list(gen_z_pool, seed // 3 or 1)[0],
        rotate_list(viral_pool, seed // 5 or 1)[0],
        rotate_list(ironic_pool, seed // 7 or 1)[0],
        rotate_list(gift_pool, seed // 11 or 1)[0],
    ]
    reserved = len(" Shirt | ") + sum(len(segment) for segment in segments) + (3 * len(segments))
    primary_phrase = truncate_primary_phrase(primary_phrase, reserved)
    title = f"{primary_phrase} Shirt | " + " | ".join(segments)

    extra_segments = rotate_list(
        [
            "Funny Trend Tee",
            "Meme Gift Shirt",
            "Gen Z Meme Tee",
            "Viral Humor Shirt",
            "Ironic Gag Gift",
        ],
        seed // 13 or 1,
    )
    for segment in extra_segments:
        candidate = f"{title} | {segment}"
        if len(candidate) <= TARGET_TITLE_MAX_LENGTH:
            title = candidate
        if len(title) >= TARGET_TITLE_MIN_LENGTH:
            break

    if len(title) < TARGET_TITLE_MIN_LENGTH:
        filler = rotate_list([" | Internet Culture Tee", " | Trendy Meme Shirt"], seed // 17 or 1)
        for segment in filler:
            candidate = f"{title}{segment}"
            if len(candidate) <= TARGET_TITLE_MAX_LENGTH:
                title = candidate
            if len(title) >= TARGET_TITLE_MIN_LENGTH:
                break

    return title[:TARGET_TITLE_MAX_LENGTH].rstrip(" |,")


def generate_etsy_tags(design_text: str, theme_keywords: list[str]) -> list[str]:
    seed = listing_seed(design_text, theme_keywords)
    base_tags = [
        "funny shirt",
        "meme shirt",
        "ironic shirt",
        "sarcastic shirt",
        "gift for him",
        "gift for her",
        "teen gift",
        "gen z humor",
        "tiktok meme",
        "viral shirt",
        "graphic tee",
        "unisex shirt",
        "oversized tee",
        "internet humor",
        "trendy shirt",
        "gag gift",
        "novelty tee",
        "meme gift",
        "humor tee",
        "funny gift",
    ]
    theme_tags = [sanitize_tag(keyword) for keyword in theme_keywords]
    rotated = rotate_list(base_tags, seed)
    candidates = dedupe_preserve_order(theme_tags + rotated)

    tags: list[str] = []
    for candidate in candidates:
        tag = sanitize_tag(candidate)
        if not tag:
            continue
        if len(tag) > ETSY_TAG_MAX_LENGTH:
            continue
        if tag in tags:
            continue
        tags.append(tag)
        if len(tags) == ETSY_TAG_LIMIT:
            break

    fallback_tags = [
        "funny tee",
        "meme tee",
        "giftable shirt",
        "viral meme tee",
        "casual graphic tee",
    ]
    for fallback in fallback_tags:
        tag = sanitize_tag(fallback)
        if tag not in tags:
            tags.append(tag)
        if len(tags) == ETSY_TAG_LIMIT:
            break

    return tags[:ETSY_TAG_LIMIT]


def generate_etsy_description(design_text: str, theme_keywords: list[str]) -> str:
    seed = listing_seed(design_text, theme_keywords)
    return rotate_list(DEFAULT_SHORT_DESCRIPTIONS, seed)[0]


def generate_listing_copy(design_text: str, theme_keywords: list[str]) -> dict[str, Any]:
    return {
        "title": generate_etsy_title(design_text, theme_keywords),
        "tags": generate_etsy_tags(design_text, theme_keywords),
        "description": generate_etsy_description(design_text, theme_keywords),
    }


class PrintifyError(RuntimeError):
    pass


class PrintifyClient:
    def __init__(self, token: str, timeout: int = 120) -> None:
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json;charset=utf-8",
                "User-Agent": "SBC Printify Shirt Product Creator",
            }
        )

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{API_BASE_URL}{path}"
        response = self.session.request(method, url, timeout=self.timeout, **kwargs)
        if response.status_code >= 400:
            raise PrintifyError(
                f"{method} {path} failed with {response.status_code}: {response.text}"
            )
        if not response.content:
            return {}
        return response.json()

    def get_shops(self) -> Any:
        return self.request("GET", "/shops.json")

    def get_blueprints(self) -> Any:
        return self.request("GET", "/catalog/blueprints.json")

    def get_print_providers(self, blueprint_id: int) -> Any:
        return self.request(
            "GET", f"/catalog/blueprints/{blueprint_id}/print_providers.json"
        )

    def get_variants(self, blueprint_id: int, print_provider_id: int) -> list[dict[str, Any]]:
        payload = self.request(
            "GET",
            f"/catalog/blueprints/{blueprint_id}/print_providers/"
            f"{print_provider_id}/variants.json",
        )
        return payload.get("variants", [])

    def upload_image(self, image_path: Path) -> dict[str, Any]:
        contents = base64.b64encode(image_path.read_bytes()).decode("ascii")
        return self.request(
            "POST",
            "/uploads/images.json",
            json={"file_name": image_path.name, "contents": contents},
        )

    def create_product(self, shop_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", f"/shops/{shop_id}/products.json", json=payload)

    def get_product(self, shop_id: int, product_id: str) -> dict[str, Any]:
        return self.request("GET", f"/shops/{shop_id}/products/{product_id}.json")

    def publish_product(self, shop_id: int, product_id: str) -> None:
        self.request(
            "POST",
            f"/shops/{shop_id}/products/{product_id}/publish.json",
            json={
                "title": True,
                "description": True,
                "images": True,
                "variants": True,
                "tags": True,
                "keyFeatures": True,
                "shipping_template": True,
            },
        )


def require_token() -> str:
    token = os.getenv("PRINTIFY_API_TOKEN")
    if not token:
        raise SystemExit("Missing PRINTIFY_API_TOKEN in your environment or .env file.")
    return token


def list_images(folder: Path) -> list[Path]:
    if not folder.exists():
        raise SystemExit(f"Image folder does not exist: {folder}")

    images = [
        path
        for path in sorted(folder.iterdir())
        if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
    ]
    if not images:
        raise SystemExit(f"No supported images found in {folder}")
    return images


def variant_matches(
    variant: dict[str, Any],
    colors: list[str],
    sizes: list[str],
    position: str,
) -> bool:
    if not variant.get("is_available", True):
        return False

    placeholders = variant.get("placeholders", [])
    if placeholders and not any(p.get("position") == position for p in placeholders):
        return False

    options = variant.get("options", {})
    if isinstance(options, dict):
        color = str(options.get("color", "")).casefold()
        size = str(options.get("size", "")).casefold()
        color_ok = not colors or any(c.casefold() == color for c in colors)
        size_ok = not sizes or any(s.casefold() == size for s in sizes)
    else:
        title = str(variant.get("title", "")).casefold()
        color = title
        size = title
        color_ok = not colors or any(c.casefold() in color for c in colors)
        size_ok = not sizes or any(s.casefold() in size for s in sizes)
    return color_ok and size_ok


def choose_variant_ids(
    client: PrintifyClient | None,
    blueprint_id: int,
    print_provider_id: int,
    explicit_variant_ids: list[int],
    colors: list[str],
    sizes: list[str],
    position: str,
) -> list[int]:
    if explicit_variant_ids:
        return explicit_variant_ids

    if client is None:
        raise SystemExit(
            "Missing PRINTIFY_API_TOKEN. It is required when variants must be "
            "looked up from the catalog. Pass --variant-ids to dry-run without a token."
        )

    variants = client.get_variants(blueprint_id, print_provider_id)
    matched = [
        int(variant["id"])
        for variant in variants
        if variant_matches(variant, colors, sizes, position)
    ]
    if not matched:
        raise SystemExit(
            "No catalog variants matched. Run --list-variants for this "
            "blueprint/provider, then pass --variant-ids or adjust --colors/--sizes."
        )
    return matched


def choose_variants(
    client: PrintifyClient | None,
    blueprint_id: int,
    print_provider_id: int,
    explicit_variant_ids: list[int],
    colors: list[str],
    sizes: list[str],
    position: str,
    default_color: str,
    default_size: str,
) -> tuple[list[dict[str, Any]], int]:
    if explicit_variant_ids:
        variants = [{"id": variant_id, "title": str(variant_id)} for variant_id in explicit_variant_ids]
    else:
        if client is None:
            raise SystemExit(
                "Missing PRINTIFY_API_TOKEN. It is required when variants must be "
                "looked up from the catalog. Pass --variant-ids to dry-run without a token."
            )
        variants = [
            variant
            for variant in client.get_variants(blueprint_id, print_provider_id)
            if variant_matches(variant, colors, sizes, position)
        ]

    if not variants:
        raise SystemExit(
            "No catalog variants matched. Run --list-variants for this "
            "blueprint/provider, then pass --variant-ids or adjust --colors/--sizes."
        )

    default_variant_id = find_default_variant_id(variants, default_color, default_size)
    return variants, default_variant_id


def find_default_variant_id(
    variants: list[dict[str, Any]],
    default_color: str,
    default_size: str,
) -> int:
    for variant in variants:
        color, size = variant_color_size(variant)
        if color.casefold() == default_color.casefold() and size.casefold() == default_size.casefold():
            return int(variant["id"])

    available = ", ".join(
        f"{variant_color_size(variant)[0]} / {variant_color_size(variant)[1]}"
        for variant in variants[:20]
    )
    raise SystemExit(
        f"Could not find default variant {default_color} / {default_size}. "
        f"First available variants: {available}"
    )


def limit_variants(
    variants: list[dict[str, Any]],
    default_variant_id: int,
    max_variants: int | None,
) -> list[dict[str, Any]]:
    if not max_variants or len(variants) <= max_variants:
        return variants

    default_variant = next(
        variant for variant in variants if int(variant["id"]) == default_variant_id
    )
    limited = [default_variant]
    limited.extend(
        variant
        for variant in variants
        if int(variant["id"]) != default_variant_id
    )
    return limited[:max_variants]


def build_product_payload(
    *,
    image_id: str,
    title: str,
    description: str,
    blueprint_id: int,
    print_provider_id: int,
    variants: list[dict[str, Any]],
    default_variant_id: int,
    price_cents: int,
    position: str,
    scale: float,
    x: float,
    y: float,
    tags: list[str],
) -> dict[str, Any]:
    variant_ids = [int(variant["id"]) for variant in variants]
    product_variants = [
        {
            "id": variant_id,
            "price": price_cents,
            "is_enabled": True,
            "is_default": variant_id == default_variant_id,
        }
        for variant_id in variant_ids
    ]

    return {
        "title": title,
        "description": description,
        "tags": tags,
        "blueprint_id": blueprint_id,
        "print_provider_id": print_provider_id,
        "variants": product_variants,
        "print_areas": [
            {
                "variant_ids": variant_ids,
                "placeholders": [
                    {
                        "position": position,
                        "images": [
                            {
                                "id": image_id,
                                "x": x,
                                "y": y,
                                "scale": scale,
                                "angle": 0,
                            }
                        ],
                    }
                ],
            }
        ],
    }


def build_shirt_record(
    *,
    image_path: Path,
    design_name: str,
    title: str,
    description: str,
    blueprint_id: int,
    print_provider_id: int,
    variants: list[dict[str, Any]],
    matched_variant_count: int,
    default_variant_id: int,
    price_cents: int,
    position: str,
    placement_name: str,
    default_color: str,
    default_size: str,
    scale: float,
    x: float,
    y: float,
    tags: list[str],
    uploaded_image: dict[str, Any] | None,
    product: dict[str, Any] | None,
    published: bool,
    status: str,
) -> dict[str, Any]:
    return {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "source_image_path": str(image_path),
        "design_name": design_name,
        "title": title,
        "description": description,
        "blueprint_id": blueprint_id,
        "print_provider_id": print_provider_id,
        "variant_ids": [int(variant["id"]) for variant in variants],
        "variant_count": len(variants),
        "matched_variant_count": matched_variant_count,
        "default_variant_id": default_variant_id,
        "default_color": default_color,
        "default_size": default_size,
        "all_variants_enabled": len(variants) == matched_variant_count,
        "price_cents": price_cents,
        "placement_position": position,
        "placement_name": placement_name,
        "x": x,
        "y": y,
        "scale": scale,
        "angle": 0,
        "tags": tags,
        "uploaded_image_id": uploaded_image.get("id") if uploaded_image else None,
        "printify_product_id": product.get("id") if product else None,
        "published_to_sales_channel": published,
        "mockup_image_urls": [
            image.get("src")
            for image in (product or {}).get("images", [])
            if image.get("src")
        ],
    }


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def product_ready_for_publish(product: dict[str, Any]) -> bool:
    images = product.get("images", [])
    return any(image.get("src") for image in images)


def wait_until_product_ready(
    client: PrintifyClient,
    shop_id: int,
    product_id: str,
    timeout_seconds: int,
    interval_seconds: int,
) -> dict[str, Any]:
    deadline = time.time() + timeout_seconds
    latest_product: dict[str, Any] | None = None

    while time.time() < deadline:
        latest_product = client.get_product(shop_id, product_id)
        if product_ready_for_publish(latest_product):
            return latest_product
        time.sleep(interval_seconds)

    raise PrintifyError(
        f"Timed out waiting for product {product_id} to finish processing images "
        f"after {timeout_seconds} seconds."
    )


def print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, sort_keys=True))


def handle_catalog_commands(args: argparse.Namespace, client: PrintifyClient) -> bool:
    if args.list_shops:
        print_json(client.get_shops())
        return True

    if args.search_blueprints is not None:
        query = args.search_blueprints.casefold()
        blueprints = client.get_blueprints()
        results = [
            bp
            for bp in blueprints
            if query in f"{bp.get('title', '')} {bp.get('brand', '')} {bp.get('model', '')}".casefold()
        ]
        print_json(results)
        return True

    if args.list_providers:
        if not args.blueprint_id:
            raise SystemExit("--list-providers requires --blueprint-id.")
        print_json(client.get_print_providers(args.blueprint_id))
        return True

    if args.list_variants:
        if not args.blueprint_id or not args.print_provider_id:
            raise SystemExit("--list-variants requires --blueprint-id and --print-provider-id.")
        print_json(client.get_variants(args.blueprint_id, args.print_provider_id))
        return True

    return False


def create_products(args: argparse.Namespace, client: PrintifyClient | None) -> None:
    missing = [
        name
        for name, value in {
            "--shop-id": args.shop_id,
            "--blueprint-id": args.blueprint_id,
            "--print-provider-id": args.print_provider_id,
        }.items()
        if not value
    ]
    if missing:
        raise SystemExit(f"Missing required settings: {', '.join(missing)}")

    variants, default_variant_id = choose_variants(
        client=client,
        blueprint_id=args.blueprint_id,
        print_provider_id=args.print_provider_id,
        explicit_variant_ids=args.variant_ids,
        colors=args.colors,
        sizes=args.sizes,
        position=args.position,
        default_color=args.default_color,
        default_size=args.default_size,
    )
    matched_variant_count = len(variants)
    variants = limit_variants(variants, default_variant_id, args.max_variants)
    variant_ids = [int(variant["id"]) for variant in variants]

    images = list_images(args.image_folder)
    print(
        f"Found {len(images)} image(s). Creating products for {len(variant_ids)} "
        f"variant(s). Default variant: {default_variant_id}"
    )
    if len(variants) < matched_variant_count:
        print(
            f"Printify matched {matched_variant_count} variant(s), but only "
            f"{len(variants)} will be enabled because Printify allows a maximum "
            f"of {args.max_variants} enabled variants per product."
        )

    for image_path in images:
        design_name = slug_to_title(image_path)
        listing_copy = generate_listing_copy(design_name, args.theme_keywords)
        title = listing_copy["title"]
        description = listing_copy["description"]
        tags = listing_copy["tags"]
        print(f"\nImage: {image_path}")

        if args.dry_run:
            fake_image_id = f"dry-run-{image_path.stem}"
            payload = build_product_payload(
                image_id=fake_image_id,
                title=title,
                description=description,
                blueprint_id=args.blueprint_id,
                print_provider_id=args.print_provider_id,
                variants=variants,
                default_variant_id=default_variant_id,
                price_cents=args.price_cents,
                position=args.position,
                scale=args.scale,
                x=args.x,
                y=args.y,
                tags=tags,
            )
            record = build_shirt_record(
                image_path=image_path,
                design_name=design_name,
                title=title,
                description=description,
                blueprint_id=args.blueprint_id,
                print_provider_id=args.print_provider_id,
                variants=variants,
                matched_variant_count=matched_variant_count,
                default_variant_id=default_variant_id,
                price_cents=args.price_cents,
                position=args.position,
                placement_name=args.placement_name,
                default_color=args.default_color,
                default_size=args.default_size,
                scale=args.scale,
                x=args.x,
                y=args.y,
                tags=tags,
                uploaded_image=None,
                product=None,
                published=False,
                status="dry_run",
            )
            print_json({"product_payload": payload, "shirt_record": record})
            continue

        if client is None:
            raise SystemExit("Missing PRINTIFY_API_TOKEN in your environment or .env file.")

        published = False
        status = "processing"
        upload = client.upload_image(image_path)
        print(f"Uploaded artwork: {upload['id']}")

        payload = build_product_payload(
            image_id=upload["id"],
            title=title,
            description=description,
            blueprint_id=args.blueprint_id,
            print_provider_id=args.print_provider_id,
            variants=variants,
            default_variant_id=default_variant_id,
            price_cents=args.price_cents,
            position=args.position,
            scale=args.scale,
            x=args.x,
            y=args.y,
            tags=tags,
        )
        product = client.create_product(args.shop_id, payload)
        print(f"Created product: {product['id']} - {product.get('title', title)}")
        status = "created"
        if args.publish:
            print("Waiting for Printify to finish processing product images before publish...")
            product = wait_until_product_ready(
                client,
                args.shop_id,
                product["id"],
                args.publish_wait_timeout_seconds,
                args.publish_wait_interval_seconds,
            )
            client.publish_product(args.shop_id, product["id"])
            published = True
            status = "published"
            print("Published to connected sales channel.")
        record = build_shirt_record(
            image_path=image_path,
            design_name=design_name,
            title=title,
            description=description,
            blueprint_id=args.blueprint_id,
            print_provider_id=args.print_provider_id,
            variants=variants,
            matched_variant_count=matched_variant_count,
            default_variant_id=default_variant_id,
            price_cents=args.price_cents,
            position=args.position,
            placement_name=args.placement_name,
            default_color=args.default_color,
            default_size=args.default_size,
            scale=args.scale,
            x=args.x,
            y=args.y,
            tags=tags,
            uploaded_image=upload,
            product=product,
            published=published,
            status=status,
        )
        append_jsonl(args.state_file, record)
        print(f"Saved shirt record: {args.state_file}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create one Printify shirt product for each image in output_images."
    )
    parser.add_argument(
        "--image-folder",
        type=Path,
        default=Path(os.getenv("PRINTIFY_IMAGE_FOLDER", "output_images")),
    )
    parser.add_argument("--shop-id", type=int, default=env_int("PRINTIFY_SHOP_ID"))
    parser.add_argument(
        "--blueprint-id",
        type=int,
        default=env_int("PRINTIFY_BLUEPRINT_ID") or DEFAULT_BLUEPRINT_ID,
    )
    parser.add_argument(
        "--print-provider-id",
        type=int,
        default=env_int("PRINTIFY_PRINT_PROVIDER_ID") or DEFAULT_PRINT_PROVIDER_ID,
    )
    parser.add_argument(
        "--variant-ids",
        type=parse_int_list,
        default=parse_int_list(os.getenv("PRINTIFY_VARIANT_IDS")),
        help="Comma-separated Printify variant IDs. If omitted, variants are selected from colors/sizes.",
    )
    parser.add_argument(
        "--colors",
        type=parse_csv,
        default=parse_csv(os.getenv("PRINTIFY_COLORS", "")),
        help="Comma-separated colors used when --variant-ids is omitted. Empty means all colors.",
    )
    parser.add_argument(
        "--sizes",
        type=parse_csv,
        default=parse_csv(os.getenv("PRINTIFY_SIZES", "")),
        help="Comma-separated sizes used when --variant-ids is omitted. Empty means all sizes.",
    )
    parser.add_argument(
        "--price-cents",
        type=int,
        default=int(os.getenv("PRINTIFY_PRICE_CENTS", str(DEFAULT_PRICE_CENTS))),
    )
    parser.add_argument(
        "--theme-keywords",
        type=parse_csv,
        default=parse_csv(os.getenv("PRINTIFY_THEME_KEYWORDS", ",".join(DEFAULT_THEME_KEYWORDS))),
    )
    parser.add_argument("--position", default=os.getenv("PRINTIFY_POSITION", DEFAULT_POSITION))
    parser.add_argument(
        "--placement-name",
        default=os.getenv("PRINTIFY_PLACEMENT_NAME", DEFAULT_PLACEMENT_NAME),
    )
    parser.add_argument(
        "--default-color",
        default=os.getenv("PRINTIFY_DEFAULT_COLOR", DEFAULT_DEFAULT_COLOR),
    )
    parser.add_argument(
        "--default-size",
        default=os.getenv("PRINTIFY_DEFAULT_SIZE", DEFAULT_DEFAULT_SIZE),
    )
    parser.add_argument("--scale", type=float, default=float(os.getenv("PRINTIFY_SCALE", "0.85")))
    parser.add_argument("--x", type=float, default=float(os.getenv("PRINTIFY_X", "0.5")))
    parser.add_argument("--y", type=float, default=float(os.getenv("PRINTIFY_Y", "0.5")))
    parser.add_argument(
        "--max-variants",
        type=int,
        default=int(os.getenv("PRINTIFY_MAX_VARIANTS", str(DEFAULT_MAX_VARIANTS))),
        help="Maximum enabled variants per product. Printify currently rejects more than 100.",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=Path(os.getenv("PRINTIFY_STATE_FILE", "printify_shirt_products.jsonl")),
    )
    parser.add_argument(
        "--publish-wait-timeout-seconds",
        type=int,
        default=int(
            os.getenv(
                "PRINTIFY_PUBLISH_WAIT_TIMEOUT_SECONDS",
                str(DEFAULT_PUBLISH_WAIT_TIMEOUT_SECONDS),
            )
        ),
        help="How long to wait for Printify product images to be ready before publishing.",
    )
    parser.add_argument(
        "--publish-wait-interval-seconds",
        type=int,
        default=int(
            os.getenv(
                "PRINTIFY_PUBLISH_WAIT_INTERVAL_SECONDS",
                str(DEFAULT_PUBLISH_WAIT_INTERVAL_SECONDS),
            )
        ),
        help="Polling interval while waiting for Printify product images to be ready.",
    )
    publish_default = env_bool("PRINTIFY_AUTO_PUBLISH", True)
    publish_group = parser.add_mutually_exclusive_group()
    publish_group.add_argument(
        "--publish",
        dest="publish",
        action="store_true",
        default=publish_default,
        help="Publish after creation.",
    )
    publish_group.add_argument(
        "--no-publish",
        dest="publish",
        action="store_false",
        help="Create the product in Printify without publishing it to the connected sales channel.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print payloads without API writes.")

    parser.add_argument("--list-shops", action="store_true")
    parser.add_argument(
        "--search-blueprints",
        nargs="?",
        const="shirt",
        help="Search catalog blueprints. Defaults to 'shirt' when no query is supplied.",
    )
    parser.add_argument("--list-providers", action="store_true")
    parser.add_argument("--list-variants", action="store_true")
    return parser


def main() -> int:
    load_env_file(Path(".env"))
    args = build_parser().parse_args()

    needs_api = (
        args.list_shops
        or args.search_blueprints is not None
        or args.list_providers
        or args.list_variants
        or not args.dry_run
        or not args.variant_ids
    )
    client = PrintifyClient(require_token()) if needs_api else None

    if client is None:
        create_products(args, client)
        return 0

    if handle_catalog_commands(args, client):
        return 0

    create_products(args, client)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
