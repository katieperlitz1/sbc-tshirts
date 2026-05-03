# gemini_tool

A single-file Python wrapper that drives Google Gemini through a real Chrome browser. It logs in, sends a prompt (optionally with an image attachment), waits for the streamed response to stabilize, scrapes the text, optionally downloads any generated output images, and exits — or stays alive as a REPL / batch runner / Python library. There is no public Gemini API for image input and image output, which is why this exists.

Everything is in `gemini_tool.py`. There's no package, no setup.py, no framework. Treat this like a sharp knife: it works, the Gemini UI will change, and when it breaks you'll read the diagnostic log and patch the relevant selector.

## What's here

```
sbc/
├── gemini_tool.py         # the whole thing (~3300 lines)
├── stage3_printify_etsy_publisher.py  # Printify/Etsy publishing workflow
├── requirements.txt       # pip deps
├── README.md              # this file
├── dog.jpg                # test asset for --image
├── diagnostics/           # auto-created per-run debug dumps
└── out/                   # default --save-images-dir target (user's choice)
```

## Requirements

Python 3.11+ (tested on 3.13). Chrome installed — `undetected-chromedriver` auto-downloads the matching driver binary on first run. Windows 11, macOS, and Linux all work; the clipboard-paste path for image uploads has platform-specific branches and the cleanest one is Windows (PowerShell + `System.Windows.Forms.Clipboard`).

Install deps:

```bash
pip install -r requirements.txt
```

The essentials are `selenium`, `undetected-chromedriver`, `pyperclip`, and `pillow`. On Windows, `pywin32` is optional — we fall back to a PowerShell subprocess if it's missing, and that's currently the supported path. On Linux you need `xclip` (X11) or `wl-copy` (Wayland) for image clipboard; text-only prompts don't need either.

## Quickstart

First run opens Chrome, waits for you to sign in, and saves cookies to `~/.gemini_cookies.json`:

```bash
python gemini_tool.py --login
```

Every subsequent run reuses those cookies. If they go stale, the tool detects it, wipes the file, and prompts you to sign in again — no manual cleanup needed.

One-shot prompt, response on stdout:

```bash
python gemini_tool.py "Explain backpropagation in two sentences."
```

Interactive REPL (keeps the browser alive across prompts — fastest for iteration):

```bash
python gemini_tool.py -i
```

Upload an image with the prompt and save any generated output images to `./out/`:

```bash
python gemini_tool.py "Regen this in purple" --image dog.jpg --save-images-dir out
```

Batch mode reads prompts line-by-line from a file and writes results to JSON, resumable on interruption:

```bash
python gemini_tool.py --batch prompts.txt --output results.json --resume
```

## CLI reference

| Flag | Purpose |
|---|---|
| `prompt` (positional) | One-off prompt. Response goes to stdout. |
| `-i`, `--interactive` | REPL mode. `/new` starts a fresh chat, `/quit` or Ctrl+C exits. |
| `--login` | Login-only. Opens browser, saves cookies, exits. Combine with `--force` to nuke the existing cookie file first. |
| `--batch PATH` | One prompt per line from `PATH`. Pair with `--output`. |
| `--output PATH` | Batch results JSON. Default: `gemini_results.json`. |
| `--resume` / `--no-resume` | Resume batch from checkpoint. Default: on. |
| `--image PATH` | Upload a local image alongside the prompt. |
| `--save-images-dir DIR` | Download any images that appear in the response to `DIR`. Omit this to skip image download entirely. |
| `--cookie-file PATH` | Override cookie jar location. Default: `~/.gemini_cookies.json`. |
| `--profile-dir PATH` | Use a persistent Chrome profile directory instead of a temp one. Useful when you want Chrome extensions / saved state to persist. |
| `--chrome-major N` | Pin the Chrome major version (e.g. 147). Only needed if `undetected-chromedriver` guesses wrong. |
| `--stdin` | Read the prompt from stdin. Avoids OS command-line length limits. |
| `--pause`, `-p` | After login, wait for ENTER before sending the prompt. Handy when debugging. |
| `--verbose`, `-v` | Force stderr status banners even when stdout is piped. |
| `--diagnostic`, `-d` | Enable the diagnostic dump. See below. |

Exit codes: `0` normal, `1` no response captured or bad CLI invocation, `130` Ctrl+C.

## Python API

```python
from gemini_tool import GeminiSession

with GeminiSession() as g:
    print(g.prompt("What's 2+2?"))
    print(g.prompt("Elaborate.", new_chat=False))  # same conversation
```

Constructor signature:

```python
GeminiSession(
    cookie_file=DEFAULT_COOKIE_FILE,   # ~/.gemini_cookies.json
    profile_dir=None,
    chrome_major=None,
    headless=False,                    # headless is fragile — see Caveats
    verbose=False,
    diagnostic=False,
    diagnostic_dir=None,
)
```

`prompt(text, new_chat=True, image_path=None, save_images_dir=None)` returns the response text as a string. Context-manager entry calls `start()`, which boots the browser and runs login; exit calls `stop()` and tears everything down. You can also call those explicitly if you'd rather not use `with`.

## Architecture — the 60-second tour

Everything flows through these five functions. When something breaks, one of them is the culprit and the diagnostic snapshots will point you at the right one.

**`init_driver` (~line 1150)** boots `undetected-chromedriver` with a curated set of CDP switches — disables automation banners, wires up performance/console logging (used by the diagnostic dump), picks a profile dir, optionally pins the Chrome major version. This is the only place Chrome is configured.

**`gemini_login` (~line 1470)** tries three auth paths in order: (1) restore from `cookie_file`, (2) reuse an existing Chrome profile, (3) open a visible browser and wait for the user to complete a manual sign-in. Each path is only considered "successful" if both `_is_chat_ready` (composer/input present) AND `_is_signed_in` (avatar/account-button visible; no "Sign in to connect to Google apps" banner) return true. Purely seeing the chat input used to be enough — it isn't, because Gemini shows the composer to anonymous users too.

**`send_prompt` (~line 1806)** is the main orchestration. It dismisses any consent / onboarding modals (`_dismiss_consent_modals`, allowlist-gated for safety), optionally uploads an image (`upload_image`), types the prompt into the composer, presses send, calls `_wait_for_response`, runs the response through `_looks_like_signed_out_deflection` to catch Gemini's "you might be signed out" template, and if `save_images_dir` is set, hands the response container to `download_generated_images`.

**`upload_image` (~line 2439)** attaches the file. The reliable path on Windows is "copy image to clipboard via PowerShell, then send Ctrl+V to the composer." The clipboard copy uses a small PowerShell script that reads the image path from the `GEMINI_CLIP_IMG_PATH` environment variable (NOT from a `-Command` positional arg — that was a pain, see the code comment). The upload attempts to trigger the hidden `<input type=file>` first; if that doesn't work it falls back to clicking through the `+ attachments` menu. The whole function logs loudly on failure — no silent passes.

**`_wait_for_response` (~line 2039)** is the hairy one. It polls the latest `<model-response>` element for text changes, debounces streaming output, and only returns when the text has been stable for a few ticks AND no "still generating" signal is active (stop-generate button, spinner, `aria-busy`, or one of the known placeholder strings like "Creating your image…" or "Thinking…"). Without the still-generating check, the tool used to happily return "Creating your image..." as if it were the final answer. There's also a `seen_real_content` gate so it doesn't return a placeholder even after the debounce clock runs out.

**`download_generated_images` (~line 2774)** extracts any output images from the last response bubble. It collects `<img>` elements piercing shadow DOMs (Gemini's `image-preview` web components), filters by URL (no avatars/favicons/sparkle icons) and natural/displayed size (≥150px), then extracts pixels via a `<canvas>` round-trip first and falls back to `fetch(src, { credentials: 'include' })` if the canvas tainted from cross-origin. Canvas-first matters because Gemini revokes `blob:` URLs after display; `fetch()` on a revoked blob returns null. The JS returns `{ total_imgs, candidate_count, results[] }` so the Python side can log exactly how many images were seen, how many passed the filter, and how many actually saved to disk.

## Diagnostic mode — the debugging protocol

Add `--diagnostic` to any invocation. You get a timestamped directory under `./diagnostics/` with:

```
20260420_173524/
├── manifest.json              # Python version, OS, argv, Chrome major, package versions
├── driver_info.json           # Selenium capabilities, session ID
├── gemini_tool.diagnostic.log # full DEBUG log incl. selenium/urllib3 chatter
├── crash_dump.txt             # traceback on unhandled exception (only if crashed)
└── snapshots/
    ├── 001_login_ok_profile/
    ├── 002_prompt_pre_send/
    └── 003_prompt_post_response/
        ├── page.html          # full DOM dump
        ├── screenshot.png     # viewport PNG
        ├── url.txt, title.txt
        ├── cookies.json
        ├── window_meta.json   # viewport size, user-agent, document.readyState
        ├── browser_console.log  # captured via goog:loggingPrefs=ALL
        └── performance.log    # CDP Network/Timing events
```

Snapshot tag prefixes tell you which path the login took: `login_ok_cookies`, `login_ok_profile`, `login_ok_manual`, `login_cookies_rejected`, `login_profile_failed`, `login_exception`. Snapshots are taken after login, before prompt submit, after the response stabilizes, and on any unhandled exception. The prompt-phase snapshot set grows when image upload is involved — you'll see `003_upload_after_trigger_click`, `004_upload_after_menu_item_click` — so you can tell which click broke.

Default debugging loop when a run fails:

1. Read `manifest.json` — confirm argv and environment.
2. Tail `gemini_tool.diagnostic.log` — look for the last `[INFO]`/`[WARNING]` from `gemini_tool:` before the failure.
3. Open the most recent snapshot's `screenshot.png` to see what Gemini was showing.
4. Open `page.html` and search for the selector you expected to match (e.g., `<model-response>`, `mat-dialog-container`).
5. Fix the selector in the corresponding helper and retry.

## Known-fragile surfaces — where to look first when Gemini changes its UI

Gemini's DOM is an Angular Material app. The parts most likely to break over time, in rough order of how often they've already broken:

The response container selector lives in `_JS_FIND_LATEST_RESPONSE_CONTAINER` (around line 2730). It tries `<model-response>`, then `<message-content>`, then `[data-message-author-role="model"]`, and falls back through a few generic "turn"-like selectors. If Gemini renames the element you'll see `_find_latest_response_container failed` in the log and an empty response text; add the new tag here.

The composer / input selector is inside `send_prompt`'s typing path. If prompts stop being submitted, the textarea / `contenteditable` div locator moved.

The attachments menu trigger used by `upload_image` is the plus-icon button near the composer. If the button's `aria-label` or class changes, the trigger click will fail and you'll see it in snapshot `003_upload_after_trigger_click`.

The placeholder phrases in `_PLACEHOLDER_RE` and `_JS_IS_STILL_GENERATING` (around line 1696) reflect Gemini's current wording ("Thinking…", "Creating your image…", etc.). When Gemini switches wording you'll either (a) hang waiting for a placeholder that will never disappear, or (b) return the placeholder as if it were the answer. Snapshot text diffs between runs are the fastest way to spot this.

The sign-in-deflection patterns in `_DEFLECTION_RE` catch Gemini's "It's possible you're signed out, or image creation isn't available in your location" template. Same story: if the template's wording changes, responses will look successful but won't actually contain generated content.

The image-extraction selectors in `download_generated_images` walk shadow DOMs looking for `<img>` elements. The size gate (≥150px each dimension) excludes the "uploaded thumbnail" chip that Gemini sometimes shows alongside the output. If Gemini starts rendering generated images to `<canvas>` directly without an `<img>` element, this whole path needs a rewrite.

## Caveats

Headless mode exists (`headless=False` default in `GeminiSession`) but Gemini aggressively sniffs headless Chrome and sometimes serves a "suspicious activity" challenge that requires a human. Production runs should stay headed.

Cookie staleness: Google rotates session cookies, and stale cookies sometimes pass the `_is_chat_ready` check but fail the first actual prompt. `_is_signed_in` catches most of this, but not all. If you see "Gemini responded with a 'you're signed out' deflection" on stderr, just re-run with `--login --force`.

Image extraction saves what's in the response container when the polling loop returns. If Gemini renders the image asynchronously after the text stabilizes (rare but observed), you might need to add a small post-response sleep before calling `download_generated_images`. It's not currently wired up because it's cost-prohibitive for the common case.

Gemini applies "Creating content from images and files" and "Prohibited use policy" consent modals the first time your account touches a new feature. `_dismiss_consent_modals` handles the known cases with an allowlist of safe button labels ("Agree", "Accept", "Got it", "Continue", "OK", "Confirm", "I understand"). If Gemini adds a new modal with a different button label, the run will hang until you click through manually. The allowlist is intentional — we don't want to auto-click anything unknown.

## Getting around in the code

Module-level constants at the top you might want to tune:

```
GEMINI_URL          = "https://gemini.google.com/app"    # line 166
DEFAULT_COOKIE_FILE = ~/.gemini_cookies.json             # line 169
PAGE_TIMEOUT        = 30                                 # line 171
RESPONSE_TIMEOUT    = 300  # per-prompt hard ceiling     # line 172
LOGIN_TIMEOUT       = 300  # manual-login wait           # line 174
DIAGNOSTIC_DIR      = "diagnostics"                      # line 251
```

`MIN_WAIT_SECONDS = 6.0` is a function-local constant inside `_wait_for_response` (line 2107) — it's the minimum elapsed time before a response can be considered "done." Bump it if you're routinely hitting the placeholder trap; lower it if you want snappier returns on short text responses.

The module docstring (lines 1–124) is a user-facing tutorial — keep it in sync with CLI behavior when you add flags. `main()` is at the bottom; `class GeminiSession` is the Python entry point and lives at line 3007.

## Status

Actively maintained by Matt. Not versioned. Changes go straight to `main`; if something regresses, roll back and rerun the diagnostic. If Gemini ships a public image-input + image-output API one day, this tool retires.
