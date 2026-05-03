# SBC T-Shirts: Automated Pinterest → Etsy Pipeline

## Overview

A fully automated pipeline that discovers trending t-shirt designs on Pinterest, uses AI to extract clean flat design images, uploads them to Printify, and publishes polished Etsy listings — all from a single search query.

---

## Pipeline Stages

### Stage 1: Pinterest Scraping

**Input:** A search query string (e.g. `"funny gen z tshirts"`, `"funny grandpa tshirt designs"`) and a target pin count.

**Steps:**
1. Launch a headless browser (Playwright or Selenium) and navigate to Pinterest search results for the given query.
2. Scroll the results page to load the specified number of pins.
3. Download each pin image and save it to a local folder, e.g. `./downloads/{query_slug}/raw/`.
4. Log which pins were collected (URL, filename, timestamp).

**Output:** A folder of raw Pinterest pin images.

---

### Stage 2: AI Design Extraction (Gemini)

**Input:** Raw pin images from Stage 1.

**Model:** Google Gemini (vision-capable model — currently `gemini-1.5-flash` or `gemini-2.0-flash`).

> Note: "nanobanana" doesn't match a known Gemini model name — clarification needed (see questions below).

**Prompt used per image:**
> "Pull the full design of this t-shirt and turn it into a clean design with a solid white background as a JPG, as if it's not on a shirt."

**Steps:**
1. For each raw image, send it to Gemini with the extraction prompt.
2. Save the returned flat design image to `./downloads/{query_slug}/flat/`.
3. Skip or flag images where no clear t-shirt design is detected.

**Output:** A folder of clean flat design JPGs, ready for printing.

---

### Stage 3: Printify Listing Creation

**Input:** Flat design images from Stage 2.

**Steps:**
1. Authenticate with the Printify API using a stored API key.
2. For each flat design:
   - Upload the image to Printify's image library.
   - Select target product(s): e.g. Bella+Canvas 3001 Unisex Jersey Tee (or configurable).
   - Apply the design to all selected print areas (front center by default).
   - Set sizes (S, M, L, XL, 2XL) and pricing (configurable base markup, e.g. retail $24.99).
   - Set colors (configurable whitelist, e.g. black, white, heather gray).
3. Create a draft product in Printify — do not publish yet.

**Output:** Printify draft product IDs linked to each design.

### Current Stage 3 Implementation

The repository now includes a concrete Stage 3 publisher at `sbc/stage3_printify_etsy_publisher.py`.

Current behavior:
1. Reads local design images from a configured folder.
2. Uploads each design to Printify.
3. Creates a unisex short-sleeve shirt product.
4. Generates Etsy-style title, tags, and short description automatically.
5. Waits for Printify product images/mockups to finish processing.
6. Publishes the product to the connected Etsy sales channel.

This implementation is currently optimized for meme / Gen Z humor shirt listings and assumes a connected Printify-to-Etsy store.

---

### Stage 4: AI-Generated Etsy Listing Copy

**Input:** Flat design image + Printify draft product ID.

**Model:** Gemini (vision) — analyzes the design image to understand the joke/meme/theme.

**Generated fields:**
- **Title** — keyword-rich, ≤140 chars, includes the core joke and "shirt" / "tee" / "gift"
- **Description** — 150–300 words: hook, product details, sizing note, gifting angle
- **Tags** — 13 Etsy tags, each ≤20 chars, covering the meme, audience, gift occasion
- **Primary category** — Clothing → Shirts & Tops → T-Shirts
- **Price** — set from Stage 3 config

**Steps:**
1. Send the flat design image to Gemini with a structured prompt requesting JSON output with all listing fields.
2. Parse and validate the JSON response.
3. Attach the copy to the Printify draft.

---

### Stage 5: Publish to Etsy via Printify

**Input:** Printify draft product with copy and design attached.

**Steps:**
1. Connect Printify shop to an Etsy store (one-time OAuth setup).
2. Call Printify's publish endpoint for the draft product — this creates a live Etsy listing.
3. Verify the listing is live by fetching its Etsy listing ID.
4. Log the Etsy listing URL and Printify product ID to a results CSV.

**Output:** Live Etsy listing with mockup images, title, description, tags, and pricing.

---

## End-to-End Flow

```
User Input: query + pin count
       │
       ▼
[Stage 1] Pinterest Scraper
       │  raw/ images
       ▼
[Stage 2] Gemini Design Extractor
       │  flat/ images
       ▼
[Stage 3] Printify Product Creator
       │  draft product IDs
       ▼
[Stage 4] Gemini Listing Copywriter
       │  title, description, tags
       ▼
[Stage 5] Publish to Etsy via Printify
       │
       ▼
Results log: etsy_listings.csv
```

---

## Configuration (planned `.env` / `config.yaml`)

| Key | Description |
|-----|-------------|
| `PINTEREST_EMAIL` | Pinterest login (for session-based scraping) |
| `PINTEREST_PASSWORD` | Pinterest login password |
| `GEMINI_API_KEY` | Google AI Studio API key |
| `PRINTIFY_API_KEY` | Printify personal access token |
| `PRINTIFY_SHOP_ID` | Your Printify shop ID |
| `ETSY_STORE_NAME` | Your Etsy store name (for verification) |
| `DEFAULT_PRODUCT_ID` | Printify blueprint ID (e.g. `12` for Bella+Canvas 3001) |
| `DEFAULT_PRINT_PROVIDER_ID` | Printify print provider ID |
| `RETAIL_PRICE` | Default retail price in USD (e.g. `24.99`) |
| `TARGET_COLORS` | Comma-separated list of color slugs to enable |

---

## Tech Stack (planned)

| Layer | Tool |
|-------|------|
| Browser automation | Playwright (Python) |
| AI vision | Google Gemini API |
| Print-on-demand | Printify REST API |
| Marketplace | Etsy (via Printify publish integration) |
| Language | Python 3.11+ |
| Config | `.env` + `python-dotenv` |
| HTTP | `httpx` or `requests` |

---

## Open Questions

Before building each stage, the following needs to be clarified:

1. **Gemini model name** — "nanobanana" doesn't match any known Gemini model. Did you mean `gemini-2.0-flash` (fast + cheap), `gemini-1.5-pro` (highest quality vision), or something else? This affects image extraction quality and cost.

2. **Pinterest authentication** — Pinterest blocks unauthenticated scrapers aggressively. Do you have a Pinterest account we should log in with, or would you prefer a cookie/session approach? Should we handle CAPTCHAs or use a proxy?

3. **Design extraction method** — Gemini can *describe* an image and generate a *text prompt*, but it cannot currently return a new image directly (image generation is a separate step). Did you intend to:
   - Use Gemini to describe the design, then pass that prompt to an image generator (e.g. Imagen, DALL-E, Stable Diffusion)?
   - Use Gemini to crop/isolate the design from the raw photo (limited — it's a language model, not a photo editor)?
   - Use a background removal API (e.g. remove.bg, PhotoRoom) to isolate the design, then Gemini to describe it?

4. **Printify product blueprint** — Which specific product(s) do you want to sell? (e.g. Bella+Canvas 3001, Gildan 5000, Next Level). This determines available colors, sizes, and mockup styles.

5. **Number of colors per design** — Should each design be listed on one shirt color, a curated set (e.g. black + white + heather), or all available colors?

6. **Pricing strategy** — Fixed retail price for all shirts, or dynamic (e.g. based on design complexity, niche, or competitor pricing)?

7. **Volume and rate limiting** — How many designs do you expect to run through the pipeline per session? Pinterest, Gemini, and Printify all have rate limits to plan around.

8. **Duplicate detection** — Should the pipeline skip designs that are visually similar to ones already in your Printify shop, or is that out of scope for now?

9. **Etsy compliance** — Etsy prohibits listings that infringe on copyrights or trademarks. Do you want a filtering step to flag designs that may contain logos, recognizable characters, or trademarked phrases before they go live?

10. **Manual review gate** — Should the pipeline publish directly to Etsy automatically (fully hands-off), or pause after Stage 4 for you to review and approve listings before they go live?
