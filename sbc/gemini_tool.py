"""
gemini_tool.py
--------------
Opens Google Gemini in a browser, submits prompts, and captures responses.

═══════════════════════════════════════════════════════════════════════════════
INTERACTIVE MODE  (recommended — keeps the browser open)
═══════════════════════════════════════════════════════════════════════════════

  Keeps a single browser session alive and reads prompts in a loop:

      python gemini_tool.py --interactive

  On first launch (no saved cookies), the browser opens and you're prompted
  to log in.  Cookies are saved automatically so future runs skip login.

  Type prompts at the "gemini> " prompt.  Special commands:
      /new     — start a fresh Gemini chat
      /quit    — exit (browser closes)
      Ctrl+C   — same as /quit

═══════════════════════════════════════════════════════════════════════════════
CALLABLE TOOL MODE
═══════════════════════════════════════════════════════════════════════════════

  From another Python script or shell pipeline:

      result = subprocess.check_output(
          ["python", "gemini_tool.py", "What is the capital of France?"],
          text=True,
      )
      # `result` contains only the response text — no banners, no logging.

  From the command line (quiet by default when stdout is piped):

      python gemini_tool.py "Explain quicksort" | tee response.txt

  Force human-readable banners even when piped:

      python gemini_tool.py --verbose "Hello"

═══════════════════════════════════════════════════════════════════════════════
LOGIN & COOKIE MANAGEMENT
═══════════════════════════════════════════════════════════════════════════════

  First-time setup — opens a browser, waits for you to log in, saves cookies:

      python gemini_tool.py --login

  Cookies are saved to ~/.gemini_cookies.json (or --cookie-file PATH) with
  owner-only permissions (0o600).  All subsequent runs load those cookies
  automatically — no login needed.

  How it works:
    1. On every run the tool first tries to restore the session from the
       saved cookie file.  Expired cookies are automatically skipped.
    2. If the cookie file is absent or the session is rejected (stale/revoked),
       the stale file is deleted and the user is prompted to sign in again.
    3. After every successful login the cookies are refreshed so the session
       stays current across runs.

  If you run ANY mode without saved cookies, the tool will automatically
  open the browser and wait for you to log in (no separate --login step needed).

  Force a fresh login (overwrite stale cookies):

      python gemini_tool.py --login --force

═══════════════════════════════════════════════════════════════════════════════
BATCH MODE
═══════════════════════════════════════════════════════════════════════════════

      python gemini_tool.py --batch prompts.txt --output results.json
      python gemini_tool.py --batch prompts.txt --output results.json --resume

═══════════════════════════════════════════════════════════════════════════════
DIAGNOSTIC MODE
═══════════════════════════════════════════════════════════════════════════════

  When a run is failing and you want a thorough log of what happened, add
  --diagnostic (or -d) to any invocation:

      python gemini_tool.py 'Hello' --diagnostic
      python gemini_tool.py -i --diagnostic
      python gemini_tool.py --login --diagnostic

  This creates a timestamped directory under ./diagnostics/ containing:

      gemini_tool.diagnostic.log   — full DEBUG log (incl. selenium/urllib3)
      manifest.json                — Python/OS/Chrome/argv/env/packages
      driver_info.json             — Selenium capabilities & session info
      crash_dump.txt               — full traceback on uncaught exceptions
      snapshots/<NN>_<tag>/        — per-phase captures:
          page.html                  DOM snapshot
          screenshot.png             visible browser viewport
          url.txt, title.txt         navigational state
          cookies.json               browser cookies
          window_meta.json           viewport / user-agent / readyState
          browser_console.log        JS console (goog:loggingPrefs=ALL)
          performance.log            CDP network & timing events
          exception.txt              traceback if triggered by an exception

  Snapshots are taken automatically after login (success or failure), before
  each prompt, after each response (incl. empty / timed-out ones), and on any
  unhandled exception.  From the Python API:

      with GeminiSession(diagnostic=True) as g:
          g.prompt("Hello")

═══════════════════════════════════════════════════════════════════════════════
PYTHON API  (import directly instead of shelling out)
═══════════════════════════════════════════════════════════════════════════════

      from gemini_tool import GeminiSession

      with GeminiSession() as g:
          answer = g.prompt("What is 2+2?")
          print(g.prompt("Follow-up question"))   # same browser session

Dependencies:
    pip install selenium undetected-chromedriver pyperclip
    # Windows image-clipboard support also needs: pip install pywin32 pillow
    # Linux image-clipboard support also needs:   apt install xclip  (or wl-copy for Wayland)
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import platform
import random
import re
import shutil
import sys
import tempfile
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional

from selenium.common.exceptions import (
    TimeoutException,
    WebDriverException,
    NoSuchElementException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

try:
    import pyperclip
except ImportError:
    pyperclip = None  # will fall back to JS clipboard paste

try:
    import undetected_chromedriver as uc
except ImportError:
    raise SystemExit("Please install: pip install undetected-chromedriver")

# ── Constants ────────────────────────────────────────────────────────────────
GEMINI_URL = "https://gemini.google.com/app"
CHECKPOINT_FILE = "gemini_checkpoint.json"
LOG_FILE = "gemini_tool.log"
DEFAULT_COOKIE_FILE = os.path.join(os.path.expanduser("~"), ".gemini_cookies.json")

PAGE_TIMEOUT = 30
RESPONSE_TIMEOUT = 300  # Gemini can take a while to generate (5 min for long prompts)
LOGIN_POLL_INTERVAL = 2  # seconds between login-detection polls
LOGIN_TIMEOUT = 300  # 5 minutes to complete manual login
BETWEEN_PROMPTS_MIN = 3.0
BETWEEN_PROMPTS_MAX = 6.0

# ── Logging ──────────────────────────────────────────────────────────────────
# File handler always active; console handler only in verbose mode.

class _SafeFlushFileHandler(logging.FileHandler):
    """FileHandler that swallows flush() errors (Google Drive VFS on Windows)."""
    def flush(self):
        try:
            super().flush()
        except OSError:
            pass

class _SafeFlushStreamHandler(logging.StreamHandler):
    """StreamHandler that swallows flush() errors."""
    def flush(self):
        try:
            super().flush()
        except OSError:
            pass

_file_handler = _SafeFlushFileHandler(LOG_FILE, encoding="utf-8")
_file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

log = logging.getLogger("gemini_tool")
log.setLevel(logging.INFO)
log.addHandler(_file_handler)

_console_handler: Optional[logging.StreamHandler] = None


def _enable_console_logging() -> None:
    global _console_handler
    if _console_handler is None:
        _console_handler = _SafeFlushStreamHandler(sys.stderr)
        _console_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        )
        log.addHandler(_console_handler)


def _is_verbose_mode() -> bool:
    """True when we should show human-readable banners and console logs."""
    return sys.stdout.isatty()


# ══════════════════════════════════════════════════════════════════════════════
# DIAGNOSTIC MODE
# ══════════════════════════════════════════════════════════════════════════════
#
# When enabled (via --diagnostic on the CLI or diagnostic=True on GeminiSession)
# the tool captures a thorough, forensic-quality log of a single run into a
# timestamped directory so failures can be investigated after the fact.
#
# What gets captured:
#   • Full DEBUG-level log file (gemini_tool.diagnostic.log) including logs
#     from selenium, urllib3, and undetected_chromedriver
#   • manifest.json  — Python/OS/Chrome/argv/env/installed package info
#   • driver_info.json — Selenium capabilities once the driver is up
#   • snapshots/<tag>/  — for each phase (post-login, pre-prompt, post-prompt,
#     on-timeout, on-exception, …) we dump:
#         page.html          — driver.page_source
#         screenshot.png     — visible browser screenshot
#         url.txt, title.txt — navigational state
#         cookies.json       — browser cookies
#         browser_console.log — JS console messages (level: ALL)
#         performance.log    — CDP network/timing events (if enabled)
#         exception.txt      — traceback if the snapshot was triggered by an exc
#   • crash_dump.txt — full traceback on any uncaught exception
#
# Usage:
#   CLI :   python gemini_tool.py 'hello' --diagnostic
#   API :   with GeminiSession(diagnostic=True) as g: g.prompt("hello")
# ══════════════════════════════════════════════════════════════════════════════

DIAGNOSTIC_DIR = "diagnostics"


class _DiagnosticState:
    """Module-level holder for diagnostic run state.

    We keep this global so existing helper functions (send_prompt, _wait_for_response,
    gemini_login, …) can opt-in to snapshotting without every call site having to
    thread a `diagnostic` parameter through.
    """

    def __init__(self) -> None:
        self.active: bool = False
        self.run_dir: Optional[Path] = None
        self.snapshot_dir: Optional[Path] = None
        self.started_at: Optional[float] = None
        self.file_handler: Optional[logging.FileHandler] = None
        self._snap_counter: int = 0
        self._sibling_loggers: list[str] = [
            "selenium",
            "urllib3",
            "undetected_chromedriver",
            "uc",
            "websockets",
        ]
        self._original_excepthook = None

    def is_active(self) -> bool:
        return self.active and self.run_dir is not None


_DIAG = _DiagnosticState()


def _enable_diagnostic_mode(base_dir: Optional[str] = None) -> Path:
    """Activate diagnostic mode.

    Creates ``<base_dir>/<YYYYMMDD_HHMMSS>/`` (base_dir defaults to ./diagnostics)
    and wires up DEBUG-level logging to a file inside it.  Safe to call more
    than once — subsequent calls are no-ops.

    Returns the run directory path.
    """
    if _DIAG.active and _DIAG.run_dir is not None:
        return _DIAG.run_dir

    base = Path(base_dir) if base_dir else Path.cwd() / DIAGNOSTIC_DIR
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = base / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "snapshots").mkdir(exist_ok=True)

    # ── Switch root/our loggers to DEBUG and attach a per-run file handler ──
    diag_log_path = run_dir / "gemini_tool.diagnostic.log"
    try:
        diag_handler = _SafeFlushFileHandler(str(diag_log_path), encoding="utf-8")
    except OSError as exc:
        # If we can't open the file we still proceed — diagnostic mode just
        # falls back to the normal gemini_tool.log.
        log.warning("Diagnostic log file could not be opened (%s); continuing "
                    "without dedicated diagnostic log.", exc)
        diag_handler = None

    if diag_handler is not None:
        diag_handler.setLevel(logging.DEBUG)
        diag_handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s:%(lineno)d "
            "[%(threadName)s] %(message)s"
        ))
        log.addHandler(diag_handler)

        # Capture logs from selenium / urllib3 / undetected_chromedriver too.
        for name in _DIAG._sibling_loggers:
            sib = logging.getLogger(name)
            sib.setLevel(logging.DEBUG)
            sib.addHandler(diag_handler)
            # Don't disable propagation — let the user see them too if console
            # logging is on.

    log.setLevel(logging.DEBUG)

    # Always mirror to stderr in diagnostic mode so the user can see progress.
    _enable_console_logging()
    if _console_handler is not None:
        _console_handler.setLevel(logging.DEBUG)

    _DIAG.active = True
    _DIAG.run_dir = run_dir
    _DIAG.snapshot_dir = run_dir / "snapshots"
    _DIAG.started_at = time.time()
    _DIAG.file_handler = diag_handler
    _DIAG._snap_counter = 0

    # Install a global excepthook so any unhandled exception lands in crash_dump.txt
    if _DIAG._original_excepthook is None:
        _DIAG._original_excepthook = sys.excepthook
        sys.excepthook = _diagnostic_excepthook

    log.info("═" * 72)
    log.info("DIAGNOSTIC MODE ENABLED — run directory: %s", run_dir)
    log.info("═" * 72)

    _write_manifest(run_dir)
    _print_stderr(f"  [diagnostic] Logging to: {run_dir}")
    return run_dir


def _write_manifest(run_dir: Path) -> None:
    """Record environment / invocation info for the current run."""
    manifest: dict = {
        "timestamp": datetime.now().isoformat(),
        "python": {
            "version": sys.version,
            "executable": sys.executable,
            "platform": sys.platform,
        },
        "os": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "processor": platform.processor(),
        },
        "cwd": os.getcwd(),
        "argv": sys.argv,
        "script_path": os.path.abspath(__file__),
        "env_subset": {
            k: os.environ.get(k)
            for k in (
                "PATH", "PYTHONPATH", "HOME", "USERPROFILE", "DISPLAY",
                "CHROME_BIN", "CHROMEDRIVER", "SELENIUM_MANAGER_DEBUG",
                "TMP", "TEMP",
            )
            if os.environ.get(k) is not None
        },
        "pyperclip_available": pyperclip is not None,
    }

    # Chrome version (best-effort)
    try:
        manifest["chrome_major"] = _detect_chrome_major()
    except Exception as exc:
        manifest["chrome_major_error"] = repr(exc)

    # Key package versions (best-effort — don't fail the run if any are missing)
    versions: dict[str, str] = {}
    for pkg_name in ("selenium", "undetected_chromedriver", "pyperclip",
                     "PIL", "win32clipboard"):
        try:
            mod = __import__(pkg_name)
            versions[pkg_name] = getattr(mod, "__version__", "unknown")
        except Exception as exc:
            versions[pkg_name] = f"import-failed: {exc.__class__.__name__}"
    manifest["packages"] = versions

    try:
        (run_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, default=str), encoding="utf-8"
        )
    except OSError as exc:
        log.warning("Could not write manifest.json: %s", exc)


def _diagnostic_excepthook(exc_type, exc_value, exc_tb) -> None:
    """sys.excepthook replacement — dumps a full traceback into the run dir."""
    try:
        if _DIAG.run_dir is not None:
            crash_path = _DIAG.run_dir / "crash_dump.txt"
            tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
            try:
                crash_path.write_text(tb_text, encoding="utf-8")
            except OSError:
                pass
            log.error("UNCAUGHT EXCEPTION — see %s", crash_path)
            log.error("%s", tb_text)
    finally:
        # Always chain to the original hook so Python still prints the traceback.
        if _DIAG._original_excepthook is not None:
            _DIAG._original_excepthook(exc_type, exc_value, exc_tb)


def _diag_snapshot(driver, tag: str, exc: Optional[BaseException] = None) -> Optional[Path]:
    """Dump page HTML, a screenshot, URL/title/cookies, and browser logs into
    the run's snapshots directory.

    Every call is gated by ``_DIAG.is_active()`` so the overhead is zero when
    diagnostic mode is off.  Every step is individually wrapped in try/except
    so one failing capture (e.g. a dead driver) doesn't prevent the others.

    Returns the snapshot directory, or None when diagnostic mode is disabled.
    """
    if not _DIAG.is_active():
        return None

    _DIAG._snap_counter += 1
    safe_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", tag)[:60] or "snapshot"
    name = f"{_DIAG._snap_counter:03d}_{safe_tag}"
    snap_dir = _DIAG.snapshot_dir / name if _DIAG.snapshot_dir else None
    if snap_dir is None:
        return None
    try:
        snap_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        log.warning("Could not create snapshot dir %s: %s", snap_dir, e)
        return None

    log.debug("Capturing diagnostic snapshot: %s", snap_dir)

    # ── URL / title ────────────────────────────────────────────────────────
    try:
        (snap_dir / "url.txt").write_text(driver.current_url or "", encoding="utf-8")
    except Exception as e:
        log.debug("snapshot url.txt failed: %s", e)
    try:
        (snap_dir / "title.txt").write_text(driver.title or "", encoding="utf-8")
    except Exception as e:
        log.debug("snapshot title.txt failed: %s", e)

    # ── Page source ────────────────────────────────────────────────────────
    try:
        html = driver.page_source or ""
        (snap_dir / "page.html").write_text(html, encoding="utf-8")
    except Exception as e:
        log.debug("snapshot page.html failed: %s", e)

    # ── Screenshot ─────────────────────────────────────────────────────────
    try:
        driver.save_screenshot(str(snap_dir / "screenshot.png"))
    except Exception as e:
        log.debug("snapshot screenshot.png failed: %s", e)

    # ── Cookies ────────────────────────────────────────────────────────────
    try:
        cookies = driver.get_cookies()
        (snap_dir / "cookies.json").write_text(
            json.dumps(cookies, indent=2, default=str), encoding="utf-8"
        )
    except Exception as e:
        log.debug("snapshot cookies.json failed: %s", e)

    # ── Window / viewport / UA ─────────────────────────────────────────────
    try:
        meta = {
            "window_size": driver.get_window_size(),
            "window_position": driver.get_window_position(),
            "user_agent": driver.execute_script("return navigator.userAgent;"),
            "viewport": driver.execute_script(
                "return {width: window.innerWidth, height: window.innerHeight};"
            ),
            "ready_state": driver.execute_script("return document.readyState;"),
            "url_hash": driver.execute_script("return location.hash;"),
        }
        (snap_dir / "window_meta.json").write_text(
            json.dumps(meta, indent=2, default=str), encoding="utf-8"
        )
    except Exception as e:
        log.debug("snapshot window_meta.json failed: %s", e)

    # ── Browser console ────────────────────────────────────────────────────
    # Requires goog:loggingPrefs to have been set; we set this in init_driver
    # whenever diagnostic mode is active.
    try:
        browser_logs = driver.get_log("browser")
        with (snap_dir / "browser_console.log").open("w", encoding="utf-8") as f:
            for entry in browser_logs:
                f.write(json.dumps(entry, default=str) + "\n")
    except Exception as e:
        log.debug("snapshot browser_console.log failed: %s", e)

    # ── Performance / network (best-effort — may not be enabled) ───────────
    try:
        perf_logs = driver.get_log("performance")
        with (snap_dir / "performance.log").open("w", encoding="utf-8") as f:
            for entry in perf_logs:
                f.write(json.dumps(entry, default=str) + "\n")
    except Exception as e:
        log.debug("snapshot performance.log unavailable: %s", e)

    # ── Exception trace ────────────────────────────────────────────────────
    if exc is not None:
        try:
            tb_text = "".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            )
            (snap_dir / "exception.txt").write_text(tb_text, encoding="utf-8")
        except Exception as e:
            log.debug("snapshot exception.txt failed: %s", e)

    log.info("Diagnostic snapshot saved: %s", snap_dir.name)
    return snap_dir


def _diag_dump_driver_info(driver) -> None:
    """Record driver.capabilities once the driver is up."""
    if not _DIAG.is_active() or _DIAG.run_dir is None:
        return
    try:
        caps = getattr(driver, "capabilities", None) or {}
        info = {
            "capabilities": caps,
            "session_id": getattr(driver, "session_id", None),
            "name": getattr(driver, "name", None),
            "detected_chrome_major": _detect_chrome_major(),
        }
        (_DIAG.run_dir / "driver_info.json").write_text(
            json.dumps(info, indent=2, default=str), encoding="utf-8"
        )
        log.debug("driver_info.json written (%d capability keys)", len(caps))
    except Exception as e:
        log.debug("Could not dump driver info: %s", e)


# ── Cookie persistence ───────────────────────────────────────────────────────

def save_cookies(driver: uc.Chrome, cookie_file: str) -> None:
    """Export the browser's cookies for gemini.google.com to a JSON file.

    The file is written with mode 0o600 (owner read/write only) to prevent
    other OS users from reading Google session tokens.  A ``_saved_at``
    metadata key is embedded so ``load_cookies`` can warn when the file is
    getting stale.
    """
    cookies = driver.get_cookies()
    relevant = [
        c for c in cookies
        if any(
            domain in (c.get("domain", ""))
            for domain in [".google.com", "gemini.google.com", ".googleapis.com"]
        )
    ]

    # Filter out cookies that are already expired so we don't save junk.
    now = time.time()
    relevant = [
        c for c in relevant
        if "expiry" not in c or c["expiry"] > now
    ]

    payload = {
        "_saved_at": now,
        "cookies": relevant,
    }

    path = Path(cookie_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")

    # Restrict file to owner-only so session tokens aren't world-readable.
    try:
        os.chmod(cookie_file, 0o600)
    except OSError:
        pass  # Windows doesn't support Unix permissions — that's fine.

    log.info(f"Saved {len(relevant)} cookies to {cookie_file}")


def load_cookies(driver: uc.Chrome, cookie_file: str) -> bool:
    """Load cookies from file into the browser.

    Returns True if valid, non-expired cookies were injected.

    The cookie file may be in two formats:
      • Legacy (list): a bare JSON array of cookie dicts (old format).
      • Current (dict): ``{"_saved_at": <epoch>, "cookies": [...]}``

    Expired cookies are skipped automatically.  A warning is logged if the
    saved session is older than 7 days (Google sessions can expire sooner).
    """
    path = Path(cookie_file)
    if not path.exists():
        log.info(f"No cookie file found at {cookie_file}")
        return False

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning(f"Failed to read cookie file: {exc}")
        return False

    # ── Parse both legacy (list) and current (dict) formats ──────────────
    if isinstance(raw, list):
        # Legacy format: bare list of cookie dicts
        cookies = raw
        saved_at = None
        log.info("Cookie file is in legacy format (bare list) — upgrading on next save.")
    elif isinstance(raw, dict):
        cookies = raw.get("cookies", [])
        saved_at = raw.get("_saved_at")
    else:
        log.warning("Unrecognised cookie file format — ignoring.")
        return False

    if not cookies:
        return False

    # ── Freshness warning ─────────────────────────────────────────────────
    if saved_at is not None:
        age_days = (time.time() - float(saved_at)) / 86400
        if age_days > 7:
            log.warning(
                "Saved cookies are %.1f days old — they may have expired. "
                "Run --login --force to refresh them.", age_days
            )

    # ── Filter out already-expired cookies ────────────────────────────────
    now = time.time()
    valid_cookies = []
    for c in cookies:
        if "expiry" in c:
            try:
                expiry = float(c["expiry"])
                if expiry <= now:
                    log.debug("Skipping expired cookie: %s", c.get("name", "?"))
                    continue
            except (ValueError, TypeError):
                pass  # If we can't parse expiry, include the cookie anyway
        valid_cookies.append(c)

    if not valid_cookies:
        log.warning("All saved cookies have expired — login required.")
        return False

    # ── Inject cookies into the browser ──────────────────────────────────
    # Must navigate to the target domain first so add_cookie() accepts them.
    try:
        driver.get("https://gemini.google.com/")
        time.sleep(1)
    except WebDriverException:
        pass

    # Selenium's add_cookie() only accepts a specific set of keys.
    # Chrome's newer cookies carry extra attributes (partitionKey, sameParty,
    # sourceScheme, sourcePort, sameSite, storeId, …) that ChromeDriver rejects
    # with an InvalidCookieDomainException or UnknownError — both of which were
    # previously swallowed by a bare `except: pass`, meaning every meaningful
    # cookie silently failed to load.
    _ALLOWED_COOKIE_KEYS = {"name", "value", "domain", "path", "secure", "httpOnly", "expiry"}

    loaded = 0
    skipped = 0
    for raw_cookie in valid_cookies:
        cookie = {k: v for k, v in raw_cookie.items() if k in _ALLOWED_COOKIE_KEYS}
        if "expiry" in cookie:
            try:
                cookie["expiry"] = int(float(cookie["expiry"]))
            except (ValueError, TypeError):
                cookie.pop("expiry", None)
        try:
            driver.add_cookie(cookie)
            loaded += 1
        except Exception as exc:
            log.debug("add_cookie failed for %s: %s", cookie.get("name", "?"), exc)
            skipped += 1

    if skipped:
        log.info("Skipped %d cookies that ChromeDriver rejected.", skipped)

    log.info(f"Loaded {loaded}/{len(valid_cookies)} cookies from {cookie_file}")
    return loaded > 0


# ══════════════════════════════════════════════════════════════════════════════
# DYNAMIC ELEMENT DISCOVERY  (replaces all hardcoded selector lists)
# ══════════════════════════════════════════════════════════════════════════════
#
# Instead of brittle CSS selectors that break when Gemini renames classes,
# these functions use JavaScript to locate elements by *functional traits*:
#   - The input is a visible, non-tiny contenteditable element (or textarea).
#   - The send button is a <button> near the input that has a send-like icon
#     or label.
#   - Responses are the largest text blocks that appeared after we submitted.
#
# Each function returns a Selenium WebElement (or list), never a selector
# string.  If heuristics all fail, we fall back to very broad queries and
# pick the best match.
# ══════════════════════════════════════════════════════════════════════════════

# ── JS: find the prompt input ────────────────────────────────────────────────

_JS_FIND_INPUT = """
// Strategy 1: aria-label hints (most reliable when present)
var ariaHints = [
    'prompt', 'message', 'ask', 'enter a prompt', 'type something',
    'talk to gemini', 'enter text', 'chat'
];
var allEditable = document.querySelectorAll(
    '[contenteditable="true"], textarea, input[type="text"]'
);
for (var i = 0; i < allEditable.length; i++) {
    var el = allEditable[i];
    if (el.offsetWidth < 50 || el.offsetHeight < 15) continue;  // too small
    var label = (
        (el.getAttribute('aria-label') || '') +
        (el.getAttribute('placeholder') || '') +
        (el.getAttribute('data-placeholder') || '')
    ).toLowerCase();
    for (var j = 0; j < ariaHints.length; j++) {
        if (label.indexOf(ariaHints[j]) !== -1) return el;
    }
}

// Strategy 2: any visible contenteditable with a role hinting at input
var ceAll = document.querySelectorAll('[contenteditable="true"]');
for (var i = 0; i < ceAll.length; i++) {
    var el = ceAll[i];
    if (el.offsetWidth < 50 || el.offsetHeight < 15) continue;
    var role = (el.getAttribute('role') || '').toLowerCase();
    if (role === 'textbox' || role === 'combobox') return el;
}

// Strategy 3: the largest visible contenteditable (likely the main input)
var best = null, bestArea = 0;
for (var i = 0; i < ceAll.length; i++) {
    var el = ceAll[i];
    var rect = el.getBoundingClientRect();
    if (rect.width < 50 || rect.height < 15) continue;
    // Prefer elements lower on the page (inputs are typically at the bottom)
    var area = rect.width * rect.height;
    var bonus = rect.top;  // higher top = further down = more likely input
    var score = area + bonus * 2;
    if (score > bestArea) { bestArea = score; best = el; }
}
if (best) return best;

// Strategy 4: fallback to any visible textarea
var tas = document.querySelectorAll('textarea');
for (var i = 0; i < tas.length; i++) {
    if (tas[i].offsetWidth > 50) return tas[i];
}

return null;
"""

# ── JS: find the send button ────────────────────────────────────────────────

_JS_FIND_SEND_BUTTON = """
var buttons = document.querySelectorAll('button');
var inputEl = arguments[0];  // pass the input element for proximity checks

// Score each button; return the best
var best = null, bestScore = -1;

for (var i = 0; i < buttons.length; i++) {
    var btn = buttons[i];
    if (btn.offsetWidth < 10 || btn.offsetHeight < 10) continue;
    if (btn.disabled) continue;

    var score = 0;
    var text = (
        (btn.textContent || '') +
        (btn.getAttribute('aria-label') || '') +
        (btn.getAttribute('data-tooltip') || '') +
        (btn.getAttribute('mattooltip') || '') +
        (btn.getAttribute('title') || '')
    ).toLowerCase();

    // Strong signals in label
    if (text.indexOf('send') !== -1) score += 100;
    if (text.indexOf('submit') !== -1) score += 80;

    // SVG send-arrow icon heuristic: button contains an SVG with a
    // path that looks like a send arrow (has a 'polygon' or 'path')
    var svg = btn.querySelector('svg');
    if (svg) {
        var paths = svg.querySelectorAll('path, polygon');
        if (paths.length > 0 && paths.length < 4) score += 30;
    }

    // Class name hints
    var cls = (btn.className || '').toLowerCase();
    if (cls.indexOf('send') !== -1) score += 60;
    if (cls.indexOf('submit') !== -1) score += 50;

    // Proximity to the input element
    if (inputEl) {
        var inputRect = inputEl.getBoundingClientRect();
        var btnRect = btn.getBoundingClientRect();
        var dist = Math.hypot(
            btnRect.left - inputRect.right,
            btnRect.top - inputRect.top
        );
        // Bonus if the button is near the right edge of the input
        if (dist < 200) score += 40;
        if (dist < 100) score += 30;
    }

    if (score > bestScore) { bestScore = score; best = btn; }
}

return best;
"""

# ── JS: count response containers ───────────────────────────────────────────

_JS_COUNT_RESPONSES = """
// Look for elements that are clearly model responses.
// We try multiple strategies and return the highest count found.

var strategies = [
    // Custom elements (Gemini web components — multiple naming conventions)
    function() { return document.querySelectorAll('model-response').length; },
    function() { return document.querySelectorAll('message-content').length; },
    function() { return document.querySelectorAll('chat-message').length; },
    function() { return document.querySelectorAll('response-container').length; },
    function() { return document.querySelectorAll('immersive-entry-chip').length; },

    // Role-based (ARIA)
    function() {
        return document.querySelectorAll(
            '[data-message-author-role="model"], [data-author-role="model"], ' +
            '[data-message-role="model"], [role="article"]'
        ).length;
    },

    // Turn-based containers (newer Gemini uses turn-based wrappers)
    function() {
        var turns = document.querySelectorAll(
            '[class*="turn"], [class*="Turn"], [class*="conversation-turn"]'
        );
        var count = 0;
        for (var i = 0; i < turns.length; i++) {
            // Only count turns that look like assistant/model turns
            var el = turns[i];
            var cls = (el.className || '').toLowerCase();
            var txt = el.textContent || '';
            if (txt.length > 20 && cls.indexOf('user') === -1) count++;
        }
        return count;
    },

    // Class heuristics: containers with "response" or "answer" in class
    function() {
        var all = document.querySelectorAll(
            '[class*="response"], [class*="answer"], [class*="Reply"]'
        );
        var containers = [];
        for (var i = 0; i < all.length; i++) {
            var el = all[i];
            if (el.offsetHeight > 40 && el.textContent.trim().length > 20) {
                containers.push(el);
            }
        }
        return containers.length;
    },

    // Markdown blocks (each response typically has one)
    function() {
        return document.querySelectorAll(
            '.markdown, [class*="markdown"], [class*="response-text"], ' +
            '[class*="generated"], [class*="model-text"]'
        ).length;
    },
];

var maxCount = 0;
for (var i = 0; i < strategies.length; i++) {
    try {
        var c = strategies[i]();
        if (c > maxCount) maxCount = c;
    } catch(e) {}
}
return maxCount;
"""

# ── JS: extract latest response text ────────────────────────────────────────

_JS_EXTRACT_RESPONSE = """
// Returns the text of the LAST model response on the page.

function getText(el) {
    if (!el) return '';
    return (el.innerText || el.textContent || '').trim();
}

function lastNonEmpty(nodeList) {
    for (var i = nodeList.length - 1; i >= 0; i--) {
        var t = getText(nodeList[i]);
        if (t.length > 5) return t;
    }
    return '';
}

// Strategy 1: model-response web component
var modelResponses = document.querySelectorAll('model-response');
if (modelResponses.length) {
    var last = modelResponses[modelResponses.length - 1];
    var md = last.querySelectorAll(
        '.markdown, [class*="markdown"], [class*="response-text"]'
    );
    var t = lastNonEmpty(md);
    if (t) return t;
    t = getText(last);
    if (t) return t;
}

// Strategy 2: message-content elements
var msgs = document.querySelectorAll('message-content');
if (msgs.length) {
    var t = getText(msgs[msgs.length - 1]);
    if (t) return t;
}

// Strategy 3: data-attribute author markers
var modelMsgs = document.querySelectorAll(
    '[data-message-author-role="model"], [data-author-role="model"], ' +
    '[data-message-role="model"]'
);
if (modelMsgs.length) {
    var t = getText(modelMsgs[modelMsgs.length - 1]);
    if (t) return t;
}

// Strategy 4: turn-based containers
var turns = document.querySelectorAll(
    '[class*="turn"], [class*="Turn"], [class*="conversation-turn"], ' +
    'chat-message, response-container'
);
if (turns.length) {
    // Walk backwards, find last non-user turn with substantial text
    for (var i = turns.length - 1; i >= 0; i--) {
        var cls = (turns[i].className || '').toLowerCase();
        if (cls.indexOf('user') !== -1) continue;
        var t = getText(turns[i]);
        if (t.length > 20) return t;
    }
}

// Strategy 5: markdown / generated text blocks (last one)
var mdBlocks = document.querySelectorAll(
    '.markdown, [class*="markdown"], [class*="generated"], [class*="model-text"]'
);
if (mdBlocks.length) {
    var t = lastNonEmpty(mdBlocks);
    if (t) return t;
}

// Strategy 6: role="article" blocks
var articles = document.querySelectorAll('[role="article"]');
if (articles.length) {
    var t = getText(articles[articles.length - 1]);
    if (t.length > 20) return t;
}

// Strategy 7: broadest fallback — largest text block on the page
// that ISN'T the input area.
var candidates = document.querySelectorAll(
    'div[class], section, article, main'
);
var bestText = '', bestLen = 0;
for (var i = 0; i < candidates.length; i++) {
    var el = candidates[i];
    var t = getText(el);
    if (el.getAttribute('contenteditable') === 'true') continue;
    if (el.tagName === 'NAV' || el.tagName === 'HEADER') continue;
    if (t.length > bestLen && t.length < 100000) {
        bestLen = t.length;
        bestText = t;
    }
}
return bestText;
"""

# ── JS: check if response is complete ───────────────────────────────────────

_JS_IS_COMPLETE = """
// Check various signals that the response has finished streaming.

// Signal 1: aria-busy="false" on the last markdown block
var mdBlocks = document.querySelectorAll(
    '.markdown, [class*="markdown"], [class*="generated"], [class*="model-text"]'
);
if (mdBlocks.length) {
    var last = mdBlocks[mdBlocks.length - 1];
    if (last.getAttribute('aria-busy') === 'false') return true;
}

// Signal 2: a "complete" footer or indicator
var footers = document.querySelectorAll(
    '[class*="footer"][class*="complete"], [class*="response"][class*="complete"], ' +
    '[class*="done"], [class*="finished"]'
);
if (footers.length > 0) return true;

// Signal 3: no active streaming animations
var cursors = document.querySelectorAll(
    '[class*="cursor"][class*="blink"], [class*="typing"], ' +
    '[class*="loading"][class*="indicator"], [class*="streaming"], ' +
    '[class*="generating"], [class*="spinner"]'
);
if (cursors.length > 0) return false;

// Signal 4: "stop generating" button means still generating
var buttons = document.querySelectorAll('button');
for (var i = 0; i < buttons.length; i++) {
    var text = (
        (buttons[i].textContent || '') +
        (buttons[i].getAttribute('aria-label') || '')
    ).toLowerCase();
    if (text.indexOf('stop') !== -1 && text.indexOf('generat') !== -1) {
        return false;
    }
}

// Signal 5: action buttons (copy, share, thumbs) visible after response
var responseContainers = document.querySelectorAll(
    'model-response, message-content, [data-message-author-role="model"], ' +
    'chat-message, response-container, [class*="turn"]:not([class*="user"]), ' +
    '[role="article"]'
);
if (responseContainers.length > 0) {
    var last = responseContainers[responseContainers.length - 1];
    var actionBtns = last.querySelectorAll(
        'button[aria-label*="copy" i], button[aria-label*="share" i], ' +
        'button[aria-label*="thumb" i], button[aria-label*="good" i], ' +
        'button[aria-label*="bad" i], button[aria-label*="like" i]'
    );
    if (actionBtns.length > 0) return true;
}

// Signal 6: the input area is visible and interactable again
var allEditable = document.querySelectorAll(
    '[contenteditable="true"], textarea'
);
for (var i = 0; i < allEditable.length; i++) {
    var el = allEditable[i];
    if (el.offsetWidth > 50 && el.offsetHeight > 15) {
        return true;
    }
}

return false;
"""

# ── JS: check if chat is ready (logged in) ──────────────────────────────────

_JS_IS_CHAT_READY = """
// Returns true if a prompt input element is visible on the page,
// meaning the user is logged in and the chat interface is loaded.
""" + _JS_FIND_INPUT + """
// (The above script returns the element or null)
"""


# ── Driver ───────────────────────────────────────────────────────────────────

def _create_ephemeral_profile() -> str:
    """Create a fresh temporary Chrome profile directory.
    Returns the path.  Caller is responsible for cleanup."""
    tmpdir = tempfile.mkdtemp(prefix="gemini_ephemeral_")
    log.info(f"Created ephemeral profile: {tmpdir}")
    return tmpdir


def _cleanup_profile(profile_dir: str) -> None:
    """Remove an ephemeral profile directory, ignoring errors."""
    try:
        shutil.rmtree(profile_dir, ignore_errors=True)
        log.info(f"Cleaned up ephemeral profile: {profile_dir}")
    except Exception as exc:
        log.warning(f"Failed to clean up profile {profile_dir}: {exc}")


def _detect_chrome_major() -> Optional[int]:
    """Auto-detect installed Chrome major version on Win/Mac/Linux."""
    import platform, subprocess, re as _re
    plat = platform.system()
    cmds: list[list[str]] = []
    if plat == "Windows":
        cmds = [
            ["reg", "query",
             r"HKEY_CURRENT_USER\Software\Google\Chrome\BLBeacon",
             "/v", "version"],
            ["powershell", "-command",
             "(Get-Item 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe')"
             ".VersionInfo.ProductVersion"],
            ["powershell", "-command",
             "(Get-Item 'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe')"
             ".VersionInfo.ProductVersion"],
        ]
    elif plat == "Darwin":
        cmds = [["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 "--version"]]
    else:
        cmds = [["google-chrome", "--version"],
                ["google-chrome-stable", "--version"],
                ["chromium-browser", "--version"],
                ["chromium", "--version"]]
    for cmd in cmds:
        try:
            out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL,
                                          timeout=10).decode()
            match = _re.search(r"(\d+)\.\d+\.\d+", out)
            if match:
                ver = int(match.group(1))
                log.info(f"Detected Chrome major version: {ver}")
                return ver
        except Exception:
            continue
    return None


def init_driver(
    chrome_major: Optional[int] = None,
    profile_dir: Optional[str] = None,
    headless: bool = False,
) -> uc.Chrome:
    """Initialise an undetected Chrome instance.

    If *profile_dir* is None, an ephemeral temp directory is created and
    attached as ``driver._ephemeral_profile`` so callers can clean it up.
    """
    ephemeral = profile_dir is None
    profile = profile_dir or _create_ephemeral_profile()
    os.makedirs(profile, exist_ok=True)

    options = uc.ChromeOptions()
    options.add_argument("--start-maximized")
    options.add_argument("--disable-notifications")
    options.add_argument("--disable-popup-blocking")
    options.add_argument("--lang=en-US")
    options.add_argument(f"--user-data-dir={profile}")

    # ── Ephemeral-session flags ──────────────────────────────────────────
    # Disable features that persist state between runs.
    options.add_argument("--disable-background-networking")
    options.add_argument("--disable-client-side-phishing-detection")
    options.add_argument("--disable-sync")
    options.add_argument("--disable-translate")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--disable-extensions")
    # Aggressive cookie / cache isolation — NetworkService flags removed:
    # --disable-features=NetworkService,NetworkServiceInProcess breaks cookie
    # handling in Chrome 110+ and was causing sessions to appear logged-out
    # even after valid cookies were injected.
    options.add_argument("--disable-site-isolation-trials")

    if headless:
        options.add_argument("--headless=new")

    # ── Diagnostic mode: enable browser + performance log capture ───────
    # Must be set as a capability BEFORE the driver is started.  Safe to leave
    # off when diagnostic mode is disabled (these logs add noticeable overhead).
    if _DIAG.is_active():
        log.debug("Diagnostic mode active — requesting goog:loggingPrefs "
                  "and performance CDP logging from Chrome.")
        try:
            options.set_capability(
                "goog:loggingPrefs",
                {"browser": "ALL", "performance": "ALL", "driver": "ALL"},
            )
        except Exception as exc:
            log.debug("Could not set goog:loggingPrefs capability: %s", exc)
        try:
            # Ask Chrome to emit network / timing CDP events.
            # NOTE: do NOT pass a `traceCategories` key — chromedriver rejects
            # empty-string values ("invalid argument: cannot be empty") and a
            # non-empty value would turn on verbose tracing we don't want.
            options.add_experimental_option(
                "perfLoggingPrefs",
                {
                    "enableNetwork": True,
                    "enablePage": True,
                },
            )
        except Exception as exc:
            log.debug("Could not set perfLoggingPrefs: %s", exc)

    version = chrome_major or _detect_chrome_major() or 146
    log.debug("Launching undetected_chromedriver (version_main=%s, headless=%s)",
              version, headless)
    driver = uc.Chrome(options=options, version_main=version)
    driver.set_page_load_timeout(PAGE_TIMEOUT)
    driver.set_script_timeout(15)  # prevent execute_script from blocking forever
    log.info(f"Using Chrome profile at: {profile}")

    # Tag ephemeral profiles so quit_driver() can clean up
    driver._ephemeral_profile = profile if ephemeral else None

    # Dump capabilities / session info so we can see what chromedriver negotiated.
    _diag_dump_driver_info(driver)
    return driver


def quit_driver(driver: uc.Chrome) -> None:
    """Quit the driver and clean up any ephemeral profile directory."""
    ephemeral = getattr(driver, "_ephemeral_profile", None)
    try:
        driver.quit()
    except Exception:
        pass
    if ephemeral:
        _cleanup_profile(ephemeral)


# ── Login detection ──────────────────────────────────────────────────────────

def _is_chat_ready(driver: uc.Chrome) -> bool:
    """Return True if the Gemini chat input is visible.

    NOTE: this can return True when SIGNED OUT too — Gemini shows an
    "Ask Gemini" input for anonymous users. Use this only as a weak signal
    that the page has loaded; combine with `_is_signed_in` for auth state.
    """
    try:
        el = driver.execute_script(_JS_FIND_INPUT)
        return el is not None
    except (TimeoutException, WebDriverException):
        return False
    except Exception:
        return False


# -----------------------------------------------------------------------------
# Signed-in / signed-out detection
# -----------------------------------------------------------------------------
# Gemini's anonymous mode shows the same "Ask Gemini" chat input as the
# authenticated UI, so checking for the input is NOT enough to know we're
# logged in.  When signed out Gemini will:
#   * Show a top-right "Sign in" button (plus a marketing nav bar)
#   * Show a "Sign in to connect to Google apps, create images, and more"
#     banner just above the input
#   * Reply to image-generation requests with a deflection like
#     "I can try to find an image like that for you, but can't create it
#     right now. It's possible you're signed out..."
#
# The following helper looks for the strong "signed-out" tells and, as a
# positive signal, a Google-Account avatar button. It defaults to False
# when ambiguous so callers warn the user instead of blindly sending a
# prompt that will be answered by a signed-out fallback model.

_JS_IS_SIGNED_IN = """
// --- Strong signed-OUT tells (short-circuit false) -------------------------

// Banner text just above the input on anonymous sessions.
var bodyText = (document.body.innerText || '').toLowerCase();
var signedOutNeedles = [
    'sign in to connect to google apps',
    'sign in to connect to google',
    'sign in to create images',
    'sign in to use image creation'
];
for (var n = 0; n < signedOutNeedles.length; n++) {
    if (bodyText.indexOf(signedOutNeedles[n]) !== -1) return false;
}

// A visible top-level "Sign in" button / link. Filter out any that are inside
// a drop-down (`[aria-hidden="true"]`) or the menu side-panel.
var signInElts = document.querySelectorAll(
    'button, a[role="button"], a[href*="accounts.google.com"]'
);
for (var i = 0; i < signInElts.length; i++) {
    var el = signInElts[i];
    if (el.offsetParent === null) continue;
    var t = (el.textContent || el.getAttribute('aria-label') || '')
                .trim().toLowerCase();
    if (t === 'sign in' || t === 'log in' || t === 'sign-in') {
        return false;
    }
}

// --- Positive signed-IN tells ----------------------------------------------

// Google account avatar/switcher button — present on every signed-in page.
var acct = document.querySelectorAll(
    'a[aria-label*="google account" i], ' +
    'button[aria-label*="google account" i], ' +
    'a[href*="accounts.google.com/SignOutOptions"], ' +
    '[aria-label*="account switcher" i]'
);
for (var j = 0; j < acct.length; j++) {
    if (acct[j].offsetParent !== null) return true;
}

// Gemini also renders a profile image <img> inside that button with
// src pointing at googleusercontent.com (the CDN for user avatars).
var imgs = document.querySelectorAll('img');
for (var k = 0; k < imgs.length; k++) {
    var src = imgs[k].getAttribute('src') || '';
    if (src.indexOf('googleusercontent.com') !== -1 && imgs[k].offsetParent !== null) {
        return true;
    }
}

// Ambiguous — default false so the caller warns loudly.
return false;
"""


def _is_signed_in(driver: uc.Chrome) -> bool:
    """Return True only if there are clear signals that a Google account is
    authenticated in this Gemini session. Defaults to False when ambiguous."""
    try:
        return bool(driver.execute_script(_JS_IS_SIGNED_IN))
    except (TimeoutException, WebDriverException):
        return False
    except Exception:
        return False


# -----------------------------------------------------------------------------
# First-run consent / onboarding modal dismissal
# -----------------------------------------------------------------------------
# Gemini occasionally shows first-run modals (e.g. "Creating content from
# images and files" with Cancel/Agree buttons) that block prompt submission
# until dismissed. We look for a cdk-overlay-pane containing a confirm-ish
# button and click it. To avoid clicking destructive prompts, we require
# the button label to be a known "ack" word AND the modal text to contain
# a known-safe phrase (generic onboarding vocabulary).

_JS_DISMISS_CONSENT = """
// Return a short description of what was clicked (or empty string if
// nothing was found). Only dismisses modals that match our allowlist.

var allowlistedPhrases = [
    'creating content from images',
    'creating content from files',
    'creating content from images and files',
    'make sure you have the necessary rights',
    'google\\'s prohibited use policy',
    'google\u2019s prohibited use policy',
    'gemini apps privacy',
    'how gemini improves',
    'your privacy',
    'turn on web search',
    'before you continue',
    'welcome to gemini',
    'get started with gemini'
];

var ackWords = ['agree', 'i agree', 'accept', 'got it', 'continue',
                'ok', 'okay', 'confirm', 'allow', 'yes', 'i understand'];

var panes = document.querySelectorAll(
    '.cdk-overlay-pane, [role="dialog"], [role="alertdialog"], mat-dialog-container'
);

for (var p = 0; p < panes.length; p++) {
    var pane = panes[p];
    if (pane.offsetParent === null) continue;  // not visible
    var paneText = (pane.innerText || pane.textContent || '').toLowerCase();
    var matched = null;
    for (var i = 0; i < allowlistedPhrases.length; i++) {
        if (paneText.indexOf(allowlistedPhrases[i]) !== -1) {
            matched = allowlistedPhrases[i];
            break;
        }
    }
    if (!matched) continue;

    var buttons = pane.querySelectorAll('button, a[role="button"]');
    for (var b = 0; b < buttons.length; b++) {
        var btn = buttons[b];
        if (btn.offsetParent === null) continue;
        if (btn.disabled) continue;
        var label = (btn.textContent || btn.getAttribute('aria-label') || '')
                        .trim().toLowerCase();
        for (var w = 0; w < ackWords.length; w++) {
            if (label === ackWords[w] || label.indexOf(ackWords[w]) === 0) {
                btn.click();
                return 'clicked:' + label + ' in modal:' + matched;
            }
        }
    }
}

return '';
"""


def _dismiss_consent_modals(driver: uc.Chrome) -> bool:
    """Best-effort dismissal of Gemini's first-run consent/onboarding modals.

    Returns True if we actually dismissed something. Only known-safe modals
    (images/files onboarding, privacy notice, welcome modal) are clicked —
    we will NOT press buttons on unknown dialogs because a stray "Agree"
    on an unexpected modal could do something destructive.
    """
    try:
        result = driver.execute_script(_JS_DISMISS_CONSENT) or ""
    except (TimeoutException, WebDriverException):
        return False
    except Exception:
        return False
    if result:
        log.info("  Dismissed consent/onboarding modal: %s", result)
        _diag_snapshot(driver, "consent_modal_dismissed")
        # Give the overlay a moment to animate away.
        time.sleep(0.6)
        return True
    return False


# -----------------------------------------------------------------------------
# Signed-out deflection detection
# -----------------------------------------------------------------------------
# When anonymous, Gemini sometimes answers instead of redirecting to sign-in,
# but its reply is a templated "can't do that while you're signed out"
# deflection. We want to surface this as a clear failure rather than
# returning the deflection text as if it were a real answer.

_DEFLECTION_RE = re.compile(
    r"(it'?s\s+possible\s+you'?re\s+signed\s+out"
    r"|you\s+(?:may|might)\s+be\s+signed\s+out"
    r"|please\s+sign\s+in\s+to"
    r"|image\s+creation\s+isn'?t\s+available\s+in\s+your\s+location"
    r"|sign\s+in\s+to\s+(?:use|create|access|connect)"
    r"|can'?t\s+create\s+(?:it|images?)\s+right\s+now)",
    re.IGNORECASE,
)


def _looks_like_signed_out_deflection(text: str) -> bool:
    """Return True if `text` matches Gemini's "you're signed out" template."""
    if not text:
        return False
    return bool(_DEFLECTION_RE.search(text))


def gemini_login(
    driver: uc.Chrome,
    cookie_file: str = DEFAULT_COOKIE_FILE,
    verbose: bool = True,
) -> None:
    """
    Ensure the user is logged in to Gemini.

    Strategy (in order):
      1. Load cookies from file → navigate to Gemini → check if chat is ready.
         If cookies load but the session is rejected (stale/expired), the cookie
         file is deleted so the next run doesn't waste time on a dead session.
      2. If the Chrome profile already has an active session, detect it.
      3. Otherwise, open the browser and wait up to LOGIN_TIMEOUT seconds for
         the user to sign in manually.  On success, cookies are saved to file.
    """
    cookie_file_existed = Path(cookie_file).exists()

    # ── Attempt 1: cookie file ─────────────────────────────────────────────
    if cookie_file_existed:
        log.info("Attempting login via saved cookies from %s ...", cookie_file)
        had_cookies = load_cookies(driver, cookie_file)

        if had_cookies:
            if verbose:
                _print_stderr("  → Saved cookies found — checking session...")
            driver.get(GEMINI_URL)
            chat_ready_seen = False
            for _ in range(15):          # wait up to 15 s for the chat UI
                time.sleep(1)
                if not _is_chat_ready(driver):
                    continue
                chat_ready_seen = True
                # Tighter check: chat input exists AND we have strong signed-in
                # signals (avatar / account button / absent "Sign in" button).
                if _is_signed_in(driver):
                    log.info("Logged in via saved cookies.")
                    if verbose:
                        _print_stderr("  ✓ Logged in automatically (saved cookies).")
                    save_cookies(driver, cookie_file)   # refresh / extend
                    _dismiss_consent_modals(driver)
                    _diag_snapshot(driver, "login_ok_cookies")
                    return
            if chat_ready_seen and not _is_signed_in(driver):
                log.warning(
                    "Chat UI loaded but sign-in state not detected — "
                    "cookies are likely stale."
                )

            # Cookies existed but the session was rejected (expired/revoked).
            log.warning(
                "Saved cookies did not restore a valid session — "
                "deleting stale cookie file: %s", cookie_file
            )
            _diag_snapshot(driver, "login_cookies_rejected")
            if verbose:
                _print_stderr(
                    "  ✗ Saved cookies appear to be stale or expired. "
                    "You will need to log in again."
                )
            try:
                os.remove(cookie_file)
            except OSError:
                pass
        else:
            log.info("Cookie file present but contained no usable cookies.")

    # ── Attempt 2: existing Chrome profile session ─────────────────────────
    log.info("Trying Chrome profile session (no cookie injection)...")
    driver.get(GEMINI_URL)
    for _ in range(10):
        time.sleep(1)
        if _is_chat_ready(driver) and _is_signed_in(driver):
            log.info("Logged in via Chrome profile session.")
            if verbose:
                _print_stderr("  ✓ Logged in automatically (browser profile).")
            save_cookies(driver, cookie_file)
            _dismiss_consent_modals(driver)
            _diag_snapshot(driver, "login_ok_profile")
            return
    _diag_snapshot(driver, "login_profile_failed")

    # ── Attempt 3: wait for manual login ──────────────────────────────────
    # Navigate to the sign-in page so the user sees it immediately.
    try:
        driver.get("https://accounts.google.com/signin")
    except WebDriverException:
        pass

    _print_stderr("")
    _print_stderr("=" * 60)
    _print_stderr("  Sign-in required")
    _print_stderr("")
    _print_stderr("  A Google sign-in page has opened in the browser.")
    _print_stderr("  Please complete the sign-in process there.")
    _print_stderr("")
    _print_stderr(f"  Your session will be saved to:")
    _print_stderr(f"    {cookie_file}")
    _print_stderr("  Future runs will log in automatically.")
    _print_stderr("=" * 60)
    _print_stderr("")

    log.info("Waiting for user to complete manual login and press ENTER...")

    try:
        input("  Press ENTER here once you have finished signing in... ")
    except EOFError:
        # Non-interactive context (e.g. piped stdin) — fall through and try anyway.
        pass

    _print_stderr("")

    # Navigate to Gemini to pick up the freshly-established session.
    try:
        driver.get(GEMINI_URL)
    except WebDriverException:
        pass

    # Give the page a brief moment to settle and receive the session cookies
    # before we capture them — but don't wait for the full chat UI yet.
    time.sleep(3)

    # Save cookies NOW, immediately after the user pressed ENTER and we
    # navigated to Gemini.  Waiting for _is_chat_ready before saving means
    # a slow page load or a missed UI heuristic would lose the session entirely.
    log.info("Manual login: saving cookies after ENTER.")
    _print_stderr("  ✓ Login confirmed — saving session for future use.")
    _print_stderr(f"    Cookies saved to: {cookie_file}")
    _print_stderr("")
    save_cookies(driver, cookie_file)

    # Now wait for the chat UI to confirm the session is actually usable.
    for _ in range(15):
        time.sleep(1)
        if _is_chat_ready(driver) and _is_signed_in(driver):
            break

    if not _is_chat_ready(driver):
        _diag_snapshot(driver, "login_chat_ui_missing")
        raise TimeoutError(
            "Gemini chat UI did not appear after login. "
            "Cookies have been saved — try running again:  python gemini_tool.py --login"
        )
    if not _is_signed_in(driver):
        _diag_snapshot(driver, "login_signed_out_after_manual")
        log.warning(
            "Chat UI is present but sign-in state not detected after manual "
            "login. Did you sign in to the right account? Continuing anyway — "
            "you will get a warning if Gemini answers as anonymous."
        )
        _print_stderr(
            "  ⚠ Warning: could not confirm signed-in state. If Gemini "
            "responds as anonymous, re-run with --login and sign in again."
        )
    else:
        _dismiss_consent_modals(driver)
    _diag_snapshot(driver, "login_ok_manual")


def _print_stderr(msg: str) -> None:
    """Print to stderr so it never contaminates stdout capture."""
    print(msg, file=sys.stderr)


# ── Prompt / Response ────────────────────────────────────────────────────────

def _find_input(driver: uc.Chrome):
    """Find the prompt input element using JS heuristics."""
    try:
        return driver.execute_script(_JS_FIND_INPUT)
    except (TimeoutException, WebDriverException) as exc:
        log.warning(f"  _find_input failed: {exc.__class__.__name__}")
        return None


def _find_send_button(driver: uc.Chrome, input_el):
    """Find the send button using JS heuristics."""
    try:
        return driver.execute_script(_JS_FIND_SEND_BUTTON, input_el)
    except (TimeoutException, WebDriverException) as exc:
        log.warning(f"  _find_send_button failed: {exc.__class__.__name__}")
        return None


def _count_responses(driver: uc.Chrome) -> int:
    """Count the number of model response containers on the page."""
    try:
        return driver.execute_script(_JS_COUNT_RESPONSES) or 0
    except (TimeoutException, WebDriverException):
        return 0
    except Exception:
        return 0


def _is_response_complete(driver: uc.Chrome) -> bool:
    """Check whether the latest response has signalled completion."""
    try:
        return bool(driver.execute_script(_JS_IS_COMPLETE))
    except (TimeoutException, WebDriverException):
        return False
    except Exception:
        return False


# -----------------------------------------------------------------------------
# "Still generating" detection
# -----------------------------------------------------------------------------
#
# The text-stability heuristic in _wait_for_response has one fatal blind spot:
# Gemini shows PROGRESS PLACEHOLDERS while it works ("Creating your image...",
# "Thinking...", "Generating...") and those placeholder strings don't change
# from poll to poll — so the stability counter fires and the tool returns the
# placeholder text as the final answer.  To fix this we combine:
#
#   1. A regex scan over the extracted response text for known placeholder
#      phrases. Matching text is treated as "still working".
#   2. A JS-side check for explicit still-working signals in the DOM:
#      stop-generating button visible, spinner/loading/progress elements,
#      aria-busy=true on the latest response container, etc.
#
# Either signal forces the stability counter back to zero so we keep polling
# until the response has genuinely settled.

# `_DOTS` matches the usual dot-dot-dot OR the Unicode horizontal ellipsis
# (U+2026, "…") that Gemini's UI uses for progress indicators like "Thinking…".
_DOTS = r"(?:\.{1,3}|…)?"
_PLACEHOLDER_RE = re.compile(
    r"(creating\s+your\s+image" + _DOTS +
    r"|creating\s+image" + _DOTS +
    r"|generating(?:\s+(?:your\s+)?image)?" + _DOTS + r"\s*$"
    r"|^\s*thinking" + _DOTS + r"\s*$"
    r"|working\s+on\s+it" + _DOTS +
    r"|just\s+a\s+moment|one\s+moment"
    r"|let\s+me\s+think" + _DOTS +
    r"|let\s+me\s+generate" + _DOTS +
    r"|drafting(?:\s+\w+)?" + _DOTS + r"\s*$"
    r"|gemini\s+said\s*$)",
    re.IGNORECASE,
)


_JS_IS_STILL_GENERATING = """
// Return true if any strong DOM signal indicates Gemini is still working.

// Signal A: a visible "stop generating" button.
var btns = document.querySelectorAll('button');
for (var i = 0; i < btns.length; i++) {
    var b = btns[i];
    if (b.offsetParent === null) continue;  // not visible
    var label = (
        (b.getAttribute('aria-label') || '') + ' ' +
        (b.textContent || '') + ' ' +
        (b.getAttribute('data-test-id') || '')
    ).toLowerCase();
    if (label.indexOf('stop') !== -1 &&
        (label.indexOf('generat') !== -1 || label.indexOf('response') !== -1)) {
        return true;
    }
    // Gemini's send-button flips to a stop glyph while responding; some builds
    // label it "stop" alone with the icon glyph.
    if ((b.getAttribute('data-test-id') || '').toLowerCase().indexOf('stop') !== -1) {
        return true;
    }
}

// Signal B: spinner / progress / generating elements in the latest response.
var containers = document.querySelectorAll(
    'model-response, message-content, [data-message-author-role="model"], ' +
    'chat-message, response-container, [role="article"]'
);
var scope = containers.length
    ? containers[containers.length - 1]
    : document.body;

var busy = scope.querySelectorAll(
    '[aria-busy="true"], ' +
    '[class*="spinner"], [class*="progress"]:not([aria-valuenow]), ' +
    '[class*="loading"], [class*="streaming"], [class*="generating"], ' +
    '[class*="thinking"], mat-progress-spinner, mat-progress-bar, ' +
    'mat-spinner, [role="progressbar"]'
);
for (var j = 0; j < busy.length; j++) {
    if (busy[j].offsetParent !== null) return true;
}

// Signal C: recognisable placeholder text inside the latest response.
var txt = (scope.innerText || scope.textContent || '').trim().toLowerCase();
var needles = [
    'creating your image', 'creating image',
    'generating image', 'generating your image',
    'thinking…', 'thinking...',
    'working on it', 'one moment',
    'drafting', 'just a moment'
];
for (var k = 0; k < needles.length; k++) {
    if (txt.indexOf(needles[k]) !== -1) return true;
}

return false;
"""


def _is_still_generating(driver: uc.Chrome, current_text: str = "") -> bool:
    """Return True if Gemini appears to still be working on the response.

    Combines DOM signals (stop button, spinners, aria-busy) with a regex scan
    of the currently-extracted response text for known placeholder phrases.
    """
    # Fast path: Python-side placeholder match on already-extracted text.
    if current_text:
        stripped = current_text.strip()
        # Very short text is often itself just a placeholder like "Thinking…".
        if stripped and len(stripped) < 60 and _PLACEHOLDER_RE.search(stripped):
            return True
        if _PLACEHOLDER_RE.search(stripped):
            return True

    # DOM-side check.
    try:
        return bool(driver.execute_script(_JS_IS_STILL_GENERATING))
    except (TimeoutException, WebDriverException):
        return False
    except Exception:
        return False


def _extract_latest_response_text(driver: uc.Chrome) -> str:
    """Extract the text of the most recent model response."""
    try:
        return driver.execute_script(_JS_EXTRACT_RESPONSE) or ""
    except (TimeoutException, WebDriverException):
        return ""
    except Exception:
        return ""


def send_prompt(
    driver: uc.Chrome,
    prompt: str,
    image_path: Optional[str] = None,
    save_images_dir: Optional[str] = None,
) -> str:
    """
    Paste a prompt into Gemini and wait for the response.
    Returns the response text, or an empty string on failure.

    Uses the OS clipboard (pyperclip + Ctrl+V) as the primary input method
    so the full prompt is pasted instantly instead of being typed character
    by character.  Falls back to JS ClipboardEvent, then send_keys.

    Args:
        image_path:      Optional local image path to attach to the prompt.
        save_images_dir: Optional directory to download any images that appear
                         in the response.  If None, image download is skipped.
    """
    _t_prompt_start = time.time()
    log.debug("send_prompt: start (prompt_len=%d, image=%s, save_images_dir=%s)",
              len(prompt), bool(image_path), save_images_dir)
    _diag_snapshot(driver, "prompt_pre_send")

    # Dismiss any first-run onboarding / consent modal that might be blocking
    # the input ("Creating content from images and files", privacy notices,
    # etc). Safe no-op if nothing is open.
    _dismiss_consent_modals(driver)

    # Detect signed-out sessions EARLY — if we're anonymous, Gemini will:
    #   * refuse image creation,
    #   * answer with a templated "you're signed out" deflection,
    #   * reject image uploads silently.
    # Warning up front is much more useful than a confused wrong answer.
    if not _is_signed_in(driver):
        log.warning(
            "send_prompt: Gemini page does not show signed-in signals "
            "(no avatar / 'Sign in' button visible). "
            "Responses may be from the anonymous fallback model."
        )
        _print_stderr(
            "  ⚠ Gemini appears to be SIGNED OUT. Image attachments and "
            "image-generation prompts will likely fail.\n"
            "    Run:  python gemini_tool.py --login   to refresh your session."
        )
        _diag_snapshot(driver, "prompt_signed_out_warning")

    baseline_count = _count_responses(driver)
    log.debug("send_prompt: baseline response container count = %d", baseline_count)

    input_el = _find_input(driver)
    if not input_el:
        log.error("Could not find Gemini input box. DOM may have changed.")
        _diag_snapshot(driver, "prompt_no_input_element")
        return ""

    # Focus and clear the input.
    # NOTE: image attachment happens AFTER text is entered so that Ctrl+A/Delete
    # cannot wipe a just-pasted image chip.
    input_el.click()
    time.sleep(0.3)
    input_el.send_keys(Keys.CONTROL + "a")
    input_el.send_keys(Keys.DELETE)
    time.sleep(0.2)

    pasted = False

    # ── Strategy 1: Real OS clipboard via pyperclip + Ctrl+V ────────
    # This is the most reliable method.  We copy the prompt to the
    # system clipboard and press Ctrl+V — the browser sees a real paste
    # event, which Quill.js handles natively.
    if pyperclip is not None and not pasted:
        try:
            pyperclip.copy(prompt)
            input_el.send_keys(Keys.CONTROL + "v")
            time.sleep(0.5)
            # Verify text appeared
            current = driver.execute_script(
                "return (arguments[0].innerText || '').trim().length;", input_el
            )
            pasted = (current or 0) > 0
            if pasted:
                log.info("  Prompt pasted via OS clipboard (%d chars).", len(prompt))
        except Exception as exc:
            log.info(f"  pyperclip paste failed: {exc}")

    # ── Strategy 2: execCommand insertText (works with Quill/contenteditable) ──
    if not pasted:
        try:
            driver.execute_script("""
                var el = arguments[1];
                el.focus();
                document.execCommand('insertText', false, arguments[0]);
            """, prompt, input_el)
            time.sleep(0.5)
            current = driver.execute_script(
                "return (arguments[0].innerText || '').trim().length;", input_el
            )
            pasted = (current or 0) > 0
            if pasted:
                log.info("  Prompt inserted via execCommand (%d chars).", len(prompt))
        except Exception as exc:
            log.info(f"  execCommand insertText failed: {exc}")

    # ── Strategy 3: send_keys line-by-line (last resort) ────────────
    if not pasted:
        log.info("  Paste methods failed — falling back to send_keys")
        lines = prompt.split('\n')
        for i, line in enumerate(lines):
            input_el.send_keys(line)
            if i < len(lines) - 1:
                input_el.send_keys(Keys.SHIFT + Keys.RETURN)
        time.sleep(0.3)

    # ── Image attachment (AFTER text so Ctrl+A/Delete can't wipe it) ────────
    # Copies the image to the OS clipboard and Ctrl+V's it into the input box.
    # Falls back to the file-input click-through if clipboard copy isn't
    # available on this platform.
    #
    # If the user asked for an image but BOTH attachment strategies fail, we
    # bail out instead of silently submitting a prompt without the image —
    # a "success" with the wrong answer is worse than a clean failure.
    if image_path:
        ok = upload_image_via_clipboard(driver, image_path)
        if not ok:
            log.error(
                "Image was requested (%s) but could not be attached — "
                "aborting send_prompt so we don't submit an image-less prompt "
                "that would silently return the wrong answer.", image_path
            )
            _print_stderr(
                f"  ✗ Image upload FAILED ({image_path}). Prompt NOT sent.\n"
                f"    Re-run with --diagnostic to capture the page state, or "
                f"install `pywin32` + `Pillow` (the most reliable clipboard path)."
            )
            _diag_snapshot(driver, "prompt_image_upload_failed")
            return ""

    # Submit: try clicking the send button first, fall back to Enter
    time.sleep(0.3)

    # 1. Wake up the frontend state manager
    # Sending a harmless key combination forces the app to evaluate the input box
    input_el.send_keys(Keys.SPACE)
    input_el.send_keys(Keys.BACKSPACE)
    time.sleep(0.5) # Give the UI time to enable the send button

    # 2. Attempt Button Click
    submitted = False
    send_btn = _find_send_button(driver, input_el)
    
    if send_btn:
        try:
            send_btn.click()
            submitted = True
            log.info("  Submitted via send button click.")
        except Exception as exc:
            log.info(f"  Send button click failed: {exc}")
            
    # 3. Robust Enter Fallback
    if not submitted:
        # Many chat UIs require Ctrl+Enter to force submit from a multiline box
        input_el.send_keys(Keys.CONTROL + Keys.RETURN)
        time.sleep(0.2)
        # If Ctrl+Enter fails, try a standard Enter as an absolute last resort
        input_el.send_keys(Keys.RETURN) 
        log.info("  Submitted via Enter key fallback.")

    # 4. Submission Verification
    # Wait briefly to see if the input box actually cleared. If it didn't,
    # the submission failed, and we should try clicking the button again via JS.
    time.sleep(0.5)
    remaining_text = driver.execute_script("return (arguments[0].innerText || '').trim().length;", input_el)
    
    if remaining_text and remaining_text > 0:
        log.warning("  Text remains in input box -- forcing submit via JS.")
        try:
            driver.execute_script("arguments[0].click();", send_btn)
        except Exception as e:
            log.warning(f"  Force click failed: {e}")

    log.info("  Waiting for Gemini response...")
    _t_wait_start = time.time()
    response_text = _wait_for_response(driver, baseline_count)
    log.debug("send_prompt: _wait_for_response returned after %.2fs "
              "(len=%d chars)", time.time() - _t_wait_start, len(response_text or ""))

    if not response_text:
        _diag_snapshot(driver, "prompt_empty_response")
    else:
        _diag_snapshot(driver, "prompt_post_response")

        # Signed-out deflection check: Gemini sometimes answers image requests
        # with a templated "it's possible you're signed out" paragraph instead
        # of redirecting to sign-in. We don't want to return that as if it
        # were a real answer — surface it loudly so the caller can re-login.
        if _looks_like_signed_out_deflection(response_text):
            signed_in_now = _is_signed_in(driver)
            log.warning(
                "Response matches signed-out deflection template "
                "(signed_in=%s, response_len=%d):\n%s",
                signed_in_now, len(response_text), response_text[:500],
            )
            _diag_snapshot(driver, "prompt_deflection_detected")
            _print_stderr(
                "  ⚠ Gemini responded with a 'you're signed out' deflection:\n"
                f"      {response_text.splitlines()[0][:160]}\n"
                "    This usually means the saved session expired. Run:\n"
                "      python gemini_tool.py --login\n"
                "    to re-authenticate."
            )
            # Still return the text so callers that WANT it (e.g. logging)
            # can see it, but they'll recognise the deflection pattern.
            # If you prefer hard failure, change to: return ""

    # Download any images that were generated as part of the response.
    if save_images_dir is not None:
        try:
            container = _find_latest_response_container(driver)
            saved = download_generated_images(
                driver, container, save_images_dir
            )
            if saved and _is_verbose_mode():
                _print_stderr(
                    f"  Downloaded {len(saved)} image(s) to {save_images_dir}/"
                )
        except Exception as exc:
            log.warning(f"  Image download step failed: {exc}")

    log.debug("send_prompt: done in %.2fs", time.time() - _t_prompt_start)
    return response_text


def _wait_for_response(driver: uc.Chrome, baseline_count: int) -> str:
    deadline = time.time() + RESPONSE_TIMEOUT

    # Snapshot the page text BEFORE the response so we can detect new text
    # even if container-counting selectors are broken.
    try:
        baseline_text = _extract_latest_response_text(driver) or ""
    except Exception:
        baseline_text = ""
    baseline_text_len = len(baseline_text)

    # Phase 1: Wait for a new response container OR new text to appear.
    consecutive_errors = 0
    while time.time() < deadline:
        try:
            current_count = _count_responses(driver)
            consecutive_errors = 0
        except Exception:
            current_count = 0
            consecutive_errors += 1
            if consecutive_errors > 10:
                log.warning("  Too many consecutive errors polling response count.")
                return ""
            time.sleep(1)
            continue

        # Primary: new response container appeared
        if current_count > baseline_count:
            log.info("  Response detected via container count (%d -> %d).",
                     baseline_count, current_count)
            break

        # Fallback: substantial new text appeared on the page even though
        # the container count didn't change (DOM structure changed).
        try:
            current_text = _extract_latest_response_text(driver) or ""
            if len(current_text) > baseline_text_len + 30:
                log.info("  Response detected via text-length change (%d -> %d).",
                         baseline_text_len, len(current_text))
                break
        except Exception:
            pass

        time.sleep(0.5)
    else:
        # Last-chance: maybe text did appear but we missed it in the loop
        final_text = _extract_latest_response_text(driver) or ""
        if len(final_text) > baseline_text_len + 30:
            log.info("  Response found at timeout boundary (%d chars).", len(final_text))
            return final_text
        log.warning("  Timed out waiting for a response container.")
        _diag_snapshot(driver, "wait_for_response_timeout_phase1")
        return ""

    response_appeared_at = time.time()

    # Phase 2: Wait for completion.
    #
    # We require BOTH of these before returning:
    #   a) The response text has been stable for STABLE_SECONDS (no new tokens).
    #   b) At least MIN_WAIT_SECONDS have elapsed since the response container
    #      appeared (guards against false-positive completion signals that fire
    #      before Gemini has actually started streaming).
    #
    # HARD_MAX_SECONDS is a wall-clock fallback: if we've been in Phase 2
    # this long, return whatever we have.

    STABLE_SECONDS = 5.0
    MIN_WAIT_SECONDS = 6.0
    HARD_MAX_SECONDS = 240.0  # 4 min hard cap in Phase 2
    POLL_INTERVAL = 0.5

    log.info("  Response container detected. Waiting for completion...")
    prev_text_normalized = ""
    best_text = ""
    stable_ticks = 0
    stable_ticks_needed = int(STABLE_SECONDS / POLL_INTERVAL)
    consecutive_errors = 0
    last_progress_log = time.time()
    # Track whether we've seen real (non-placeholder) content at least once.
    # Image-generation prompts can legitimately produce a tiny text reply
    # (e.g. "Here's your image.") plus an <img>; we want to treat that as
    # real content once placeholders clear.
    seen_real_content = False
    last_still_generating_log = 0.0

    while time.time() < deadline:
        elapsed = time.time() - response_appeared_at

        # Hard wall-clock fallback
        if elapsed >= HARD_MAX_SECONDS:
            best = _extract_latest_response_text(driver)
            if best:
                log.info("  Hard max wait (%.0fs) — returning best text (%d chars).",
                         elapsed, len(best))
                return best
            log.warning("  Hard max wait reached with no text.")
            return ""

        try:
            text = _extract_latest_response_text(driver)
            consecutive_errors = 0
        except Exception:
            consecutive_errors += 1
            if consecutive_errors > 10:
                log.warning("  Too many consecutive errors extracting text.")
                return best_text
            time.sleep(1)
            continue

        normalized = (text or "").rstrip()
        if text and len(text) > len(best_text):
            best_text = text

        # Is Gemini still working on it?  This check combines a placeholder-
        # text regex scan with a DOM probe (stop-generating button, spinners,
        # aria-busy, mat-progress-* elements).  If yes, we treat the current
        # text as non-final and deliberately keep the stability counter at 0
        # so we don't return the placeholder.
        still_generating = _is_still_generating(driver, text or "")

        if still_generating:
            # Placeholder / spinner present — reset stability and keep waiting.
            stable_ticks = 0
            if time.time() - last_still_generating_log > 5:
                log.debug(
                    "  Still generating (placeholder or spinner present, textLen=%d). "
                    "Holding off completion.",
                    len(text or ""),
                )
                last_still_generating_log = time.time()
        else:
            if normalized and not _PLACEHOLDER_RE.search(normalized):
                seen_real_content = True
            if normalized and normalized == prev_text_normalized:
                stable_ticks += 1
            else:
                stable_ticks = 0

        prev_text_normalized = normalized

        # Periodic progress logging
        if time.time() - last_progress_log > 30:
            log.info(
                "  Still waiting... elapsed=%.0fs, textLen=%d, stableTicks=%d, "
                "stillGenerating=%s, seenReal=%s",
                elapsed, len(text or ""), stable_ticks,
                still_generating, seen_real_content,
            )
            last_progress_log = time.time()

        # We only declare completion once:
        #   * we've waited at least MIN_WAIT_SECONDS,
        #   * we have some text,
        #   * no still-generating signal is active, and
        #   * either the completion heuristic OR the stability counter fires.
        # The extra seen_real_content gate keeps us from returning a very
        # short placeholder that momentarily passed the regex (belt-and-
        # suspenders for non-English placeholder strings we don't match).
        if (elapsed >= MIN_WAIT_SECONDS and text and not still_generating
                and (seen_real_content or len(normalized) > 60)):
            if _is_response_complete(driver) and stable_ticks >= 4:
                log.info("  Completion signal + stable text — done.")
                return text

            if stable_ticks >= stable_ticks_needed:
                log.info("  Text stable for %.1fs — done.", STABLE_SECONDS)
                return text

        time.sleep(POLL_INTERVAL)

    log.warning("  Timed out (%.0fs), returning best available text.", RESPONSE_TIMEOUT)
    _diag_snapshot(driver, "wait_for_response_timeout_phase2")
    return _extract_latest_response_text(driver) or best_text



# =============================================================================
# IMAGE UPLOAD / DOWNLOAD
# =============================================================================

def _copy_image_to_clipboard(image_path: str) -> bool:
    """Copy a local image file to the OS clipboard.

    Supports macOS, Windows, and Linux (requires xclip or xdotool+xsel on Linux).
    Returns True on success, False if no suitable method was available.
    """
    import platform
    import subprocess
    plat = platform.system()
    abs_path = os.path.abspath(image_path)

    if plat == "Darwin":
        # osascript can write PNG or JPEG data directly to the clipboard.
        for applescript in [
            # Try PNG first (lossless)
            f'set the clipboard to (read (POSIX file "{abs_path}") as «class PNGf»)',
            # JPEG fallback
            f'set the clipboard to (read (POSIX file "{abs_path}") as JPEG picture)',
        ]:
            try:
                subprocess.run(
                    ["osascript", "-e", applescript],
                    check=True, timeout=10,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                log.info("  Image copied to clipboard via osascript.")
                return True
            except Exception:
                continue

    elif plat == "Windows":
        # Strategy 1 (preferred): Pillow + win32clipboard (pywin32). This is the
        # most reliable path — Gemini's Quill input receives a true CF_DIB paste.
        try:
            import io
            import win32clipboard  # part of pywin32
            from PIL import Image   # pip install pillow

            img = Image.open(abs_path).convert("RGB")
            buf = io.BytesIO()
            img.save(buf, "BMP")
            # BMP data starts with a 14-byte file header that clipboard doesn't want.
            dib_data = buf.getvalue()[14:]

            win32clipboard.OpenClipboard()
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib_data)
            win32clipboard.CloseClipboard()
            log.info("  Image copied to clipboard via win32clipboard.")
            return True
        except ImportError:
            log.info(
                "  pywin32/Pillow not installed — falling back to PowerShell "
                "clipboard (install pywin32+pillow for faster clipboard copy)."
            )
        except Exception as exc:
            log.warning(f"  win32clipboard copy failed: {exc}")

        # Strategy 2: PowerShell + .NET (System.Windows.Forms.Clipboard). Ships
        # with every Windows since 7, requires no pip packages.  We invoke
        # powershell.exe and have it load the image and write it to the
        # clipboard via the Forms API.
        #
        # Notes:
        #   - ApartmentState STA is required for clipboard access.
        #   - We pass the path through an ENV VARIABLE, not a -Command arg.
        #     Earlier attempts used `-Command "param(...) ..." -p path` but
        #     PowerShell's -Command does NOT reliably feed trailing args
        #     into the script's param() block; it treats them as additional
        #     commands. The result was `$p` being $null and FromFile()
        #     throwing "The path is not of a legal form." Using $env:... is
        #     immune to quoting pitfalls with spaces, apostrophes, drive
        #     letters (G:\My Drive\...), etc.
        ps_script = (
            "try { "
            "  Add-Type -AssemblyName System.Windows.Forms; "
            "  Add-Type -AssemblyName System.Drawing; "
            "  $p = $env:GEMINI_CLIP_IMG_PATH; "
            "  if (-not $p) { throw 'GEMINI_CLIP_IMG_PATH env var is empty' }; "
            "  if (-not (Test-Path -LiteralPath $p)) { throw \"File not found: $p\" }; "
            "  $img = [System.Drawing.Image]::FromFile($p); "
            "  [System.Windows.Forms.Clipboard]::SetImage($img); "
            "  $img.Dispose(); "
            "  exit 0 "
            "} catch { "
            "  [Console]::Error.WriteLine($_.Exception.Message); "
            "  exit 1 "
            "}"
        )
        ps_env = os.environ.copy()
        ps_env["GEMINI_CLIP_IMG_PATH"] = abs_path
        for exe in ("powershell.exe", "pwsh.exe"):
            try:
                completed = subprocess.run(
                    [
                        exe,
                        "-NoProfile", "-NonInteractive",
                        "-STA",
                        "-ExecutionPolicy", "Bypass",
                        "-Command", ps_script,
                    ],
                    timeout=20,
                    capture_output=True,
                    text=True,
                    env=ps_env,
                )
                if completed.returncode == 0:
                    log.info("  Image copied to clipboard via %s (.NET).", exe)
                    return True
                else:
                    log.warning(
                        "  %s clipboard copy exited %d: %s",
                        exe, completed.returncode,
                        (completed.stderr or "").strip() or "(no stderr)",
                    )
            except FileNotFoundError:
                continue  # try the next shell
            except Exception as exc:
                log.warning("  %s clipboard copy failed: %s", exe, exc)

    else:
        # Linux: try xclip, then wl-copy (Wayland), then xdotool+xsel.
        ext = os.path.splitext(abs_path)[1].lower().lstrip(".")
        mime = "image/png" if ext in ("png", "") else f"image/{ext}"

        for cmd in [
            ["xclip", "-selection", "clipboard", "-t", mime, "-i", abs_path],
            ["wl-copy", "--type", mime],  # Wayland; reads from stdin
        ]:
            try:
                if cmd[0] == "wl-copy":
                    with open(abs_path, "rb") as f:
                        subprocess.run(cmd, stdin=f, check=True, timeout=10,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    subprocess.run(cmd, check=True, timeout=10,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                log.info("  Image copied to clipboard via %s.", cmd[0])
                return True
            except FileNotFoundError:
                continue  # tool not installed
            except Exception as exc:
                log.warning(f"  {cmd[0]} failed: {exc}")
                continue

    log.warning(
        "  Could not copy image to clipboard — no suitable tool found for %s. "
        "Try installing xclip (Linux) or ensure pywin32+Pillow are installed (Windows).",
        plat,
    )
    return False


def upload_image_via_clipboard(driver: uc.Chrome, image_path: str) -> bool:
    """Attach an image to the Gemini prompt by copying it to the OS clipboard
    and pasting it directly into the input box with Ctrl+V.

    This is simpler and more reliable than the file-input approach because it
    doesn't depend on Gemini's attachment button UI (which changes frequently).

    Falls back to :func:`upload_image` (the file-input method) if the clipboard
    approach is unavailable or fails.
    """
    log.info(f"Attempting clipboard-paste image upload: {image_path}")
    abs_path = os.path.abspath(image_path)

    if not os.path.exists(abs_path):
        log.error(f"Image not found: {abs_path}")
        return False

    # 1. Put the image on the OS clipboard.
    if not _copy_image_to_clipboard(abs_path):
        log.warning("  Clipboard copy unavailable — falling back to file-input method.")
        return upload_image(driver, image_path)

    # 2. Find the Gemini prompt input and focus it.
    input_el = _find_input(driver)
    if not input_el:
        log.error("  Could not find Gemini input box for clipboard paste.")
        return False

    input_el.click()
    time.sleep(0.3)

    # 3. Paste with Ctrl+V — the browser receives a real trusted paste event.
    input_el.send_keys(Keys.CONTROL + "v")
    time.sleep(2)  # give Gemini time to process the pasted image

    # 4. Verify an attachment chip / thumbnail appeared.
    has_attachment = driver.execute_script("""
        // Look for the image thumbnail / attachment chip Gemini shows after paste.
        var hints = [
            'img[src*="blob:"]',
            '[class*="thumbnail"]',
            '[class*="attachment"]',
            '[class*="chip"]',
            '[class*="preview"]',
            '[aria-label*="image" i]',
            '[aria-label*="attached" i]',
        ];
        for (var i = 0; i < hints.length; i++) {
            if (document.querySelector(hints[i])) return true;
        }
        return false;
    """)

    if has_attachment:
        log.info("  Image pasted via clipboard successfully (attachment confirmed).")
        return True
    else:
        # The paste may still have worked even if we can't detect the chip —
        # Gemini's DOM varies.  Log a warning but don't bail out.
        log.warning(
            "  Clipboard paste sent but no attachment chip detected. "
            "The image may still be attached — proceeding."
        )
        return True


def upload_image(driver: uc.Chrome, image_path: str) -> bool:
    """Attach an image via Gemini's attachment button (file-input path).

    Current Gemini UI flow (Angular Material based):

        1. Click the "+" button next to the prompt input. This does NOT
           directly show a file picker — it opens a Material menu in a
           cdk-overlay-pane attached to the end of <body>.
        2. Click an "Upload file" / "Upload image" / "Upload from computer"
           item inside that menu. Only now does Gemini inject a real
           <input type="file"> into the DOM.
        3. ChromeDriver's send_keys on the <input type="file"> hands the
           file to the browser without going through the OS file picker.

    We also keep a legacy single-click fallback for older UIs where the
    "+" button wires a file input directly.

    Why not synthetic drag-and-drop?  JavaScript-dispatched DragEvent /
    DataTransfer objects carry ``isTrusted = false`` and are silently
    ignored by Chrome for security reasons — there is no JS trickery that
    can make a fake drop actually upload a file.
    """
    log.info(f"Uploading image: {image_path}")
    abs_path = os.path.abspath(image_path)

    if not os.path.exists(abs_path):
        log.error(f"Image not found: {abs_path}")
        return False

    # ── How many file inputs already exist?  We use the count as a signal
    # that a click spawned a NEW one.
    def _all_file_inputs():
        try:
            return driver.find_elements(By.CSS_SELECTOR, 'input[type="file"]')
        except (TimeoutException, WebDriverException):
            return []

    file_inputs_before = _all_file_inputs()
    log.debug("  upload_image: %d <input type=file> elements before any click.",
              len(file_inputs_before))

    # ── Step 1: find and click the "+" attachment trigger ─────────────────
    _JS_FIND_UPLOAD_TRIGGER = """
    // Find the '+' / attachment trigger button sitting in or adjacent to the
    // prompt input area.  We prefer buttons whose aria-label / tooltip mention
    // upload/attach/add/plus, and fall back to icon-only buttons near the
    // bottom of the page (where the prompt box lives).
    var buttons = document.querySelectorAll('button, [role="button"]');
    var hints = [
        'upload', 'attach', 'attachment', 'add file', 'add image',
        'add photo', 'add files', 'add photos', 'add media', 'insert',
        'media', 'plus', 'add', 'open upload menu', 'upload menu',
    ];
    var vh = window.innerHeight || 800;
    var best = null, bestScore = -1;
    for (var i = 0; i < buttons.length; i++) {
        var btn = buttons[i];
        if (btn.offsetWidth < 12 || btn.offsetHeight < 12) continue;
        if (btn.disabled) continue;
        if (btn.getAttribute('aria-hidden') === 'true') continue;

        var label = (
            (btn.getAttribute('aria-label') || '') + ' ' +
            (btn.getAttribute('data-tooltip') || '') + ' ' +
            (btn.getAttribute('mattooltip') || '') + ' ' +
            (btn.getAttribute('title') || '') + ' ' +
            (btn.className || '')
        ).toLowerCase();
        var score = 0;
        for (var j = 0; j < hints.length; j++) {
            if (label.indexOf(hints[j]) !== -1) score += 10;
        }

        // Material icons: look for known icon names inside the button
        var icon = btn.querySelector('mat-icon, [class*="material-icons"], [class*="google-symbols"]');
        if (icon) {
            var ic = (icon.textContent || '').toLowerCase().trim();
            if (ic === 'add' || ic === 'add_circle' ||
                ic === 'attach_file' || ic === 'attachment' ||
                ic === 'add_photo_alternate' || ic === 'image' ||
                ic === 'upload') score += 40;
        }

        // "+" text content
        var txt = (btn.textContent || '').trim();
        if (txt === '+' || txt === '\uFF0B') score += 25;

        // Icon-only buttons near the prompt box (bottom of page)
        var rect = btn.getBoundingClientRect();
        if (rect.top > vh * 0.55 && !txt && btn.querySelector('svg, mat-icon')) {
            score += 5;
        }

        if (score > bestScore) { bestScore = score; best = btn; }
    }
    return bestScore > 0 ? best : null;
    """

    try:
        upload_btn = driver.execute_script(_JS_FIND_UPLOAD_TRIGGER)
    except (TimeoutException, WebDriverException) as exc:
        log.warning("  upload_image: JS error finding upload trigger: %s",
                    exc.__class__.__name__)
        upload_btn = None

    if not upload_btn:
        log.warning("  upload_image: no attachment trigger button found.")
        _diag_snapshot(driver, "upload_no_trigger")
        return False

    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});",
                              upload_btn)
        # Log what we're about to click so the diagnostic log shows which DOM
        # element we're actually targeting.
        try:
            info = driver.execute_script(
                "var b = arguments[0];"
                "return {label: b.getAttribute('aria-label'),"
                " tooltip: b.getAttribute('data-tooltip') || b.getAttribute('mattooltip'),"
                " cls: b.className, tag: b.tagName,"
                " text: (b.textContent||'').trim().slice(0, 60)};",
                upload_btn,
            )
            log.info("  Upload trigger target: %s", info)
        except Exception:
            pass
        driver.execute_script("arguments[0].click();", upload_btn)
        log.info("  Clicked attachment trigger.")
    except Exception as exc:
        log.warning("  Could not click upload trigger: %s", exc)
        _diag_snapshot(driver, "upload_trigger_click_failed", exc=exc)

    _diag_snapshot(driver, "upload_after_trigger_click")

    # ── Legacy UI shortcut: did a file input appear directly? ─────────────
    time.sleep(0.5)
    legacy_input = _find_new_file_input(driver, exclude=file_inputs_before)
    if legacy_input is not None:
        log.info("  Legacy UI: <input type=file> appeared directly after "
                 "trigger click.")
        return _send_file_to_input(legacy_input, abs_path)

    # ── Step 2: new UI — wait for overlay menu, click "Upload" item ───────
    # Gemini's menu lives in a portal attached to <body>.  Material uses
    # .cdk-overlay-pane / [role="menu"] / mat-menu-panel as the host.
    _JS_FIND_UPLOAD_MENU_ITEM = """
    // Look for menu items in any open overlay that sound like "Upload ...".
    var menus = document.querySelectorAll(
        '.cdk-overlay-pane, mat-menu-panel, [role="menu"], [role="dialog"], ' +
        '.mat-mdc-menu-panel, [class*="menu-panel"], [class*="overlay-pane"]'
    );
    if (!menus.length) return null;

    var hints = [
        'upload file', 'upload files', 'upload image', 'upload images',
        'upload photo', 'upload photos', 'upload from', 'add file',
        'add image', 'add photo', 'from computer', 'choose file',
        'choose photo', 'your files', 'browse', 'image file',
    ];

    var bestItem = null, bestScore = -1;
    for (var m = 0; m < menus.length; m++) {
        var items = menus[m].querySelectorAll(
            'button, [role="menuitem"], [role="option"], a, li'
        );
        for (var i = 0; i < items.length; i++) {
            var it = items[i];
            if (it.offsetWidth < 8 || it.offsetHeight < 8) continue;
            var text = ((it.textContent || '') + ' ' +
                        (it.getAttribute('aria-label') || '')).toLowerCase();
            var score = 0;
            for (var j = 0; j < hints.length; j++) {
                if (text.indexOf(hints[j]) !== -1) score += 20;
            }
            // Standalone "upload" word
            if (/\\bupload\\b/.test(text)) score += 10;
            // Discourage menu items that are clearly NOT for local upload
            if (text.indexOf('drive') !== -1) score -= 5;
            if (text.indexOf('photos') !== -1 &&
                text.indexOf('google') !== -1) score -= 5;

            if (score > bestScore) { bestScore = score; bestItem = it; }
        }
    }
    return bestScore > 0 ? bestItem : null;
    """

    menu_item = None
    for attempt in range(8):  # up to ~4s waiting for the menu to animate in
        time.sleep(0.5)
        try:
            menu_item = driver.execute_script(_JS_FIND_UPLOAD_MENU_ITEM)
        except (TimeoutException, WebDriverException) as exc:
            log.debug("  upload_image: JS menu search failed: %s",
                      exc.__class__.__name__)
            menu_item = None
        if menu_item is not None:
            break

    if menu_item is not None:
        try:
            info = driver.execute_script(
                "var b = arguments[0];"
                "return {label: b.getAttribute('aria-label'),"
                " text: (b.textContent||'').trim().slice(0, 80),"
                " cls: b.className, tag: b.tagName};",
                menu_item,
            )
            log.info("  Menu item target: %s", info)
        except Exception:
            pass
        try:
            driver.execute_script("arguments[0].click();", menu_item)
            log.info("  Clicked upload menu item.")
        except Exception as exc:
            log.warning("  Could not click menu item: %s", exc)
            _diag_snapshot(driver, "upload_menu_item_click_failed", exc=exc)
        _diag_snapshot(driver, "upload_after_menu_item_click")
    else:
        log.warning(
            "  No 'Upload …' menu item found after clicking the attachment "
            "trigger. Either the menu did not open, or its contents don't "
            "contain an upload option we recognise."
        )
        _diag_snapshot(driver, "upload_no_menu_item")
        # Continue anyway — older UIs skipped the menu and already showed the
        # file input, which we'd have caught in the legacy-UI check.

    # ── Step 3: wait for a fresh <input type="file"> ──────────────────────
    file_input = None
    for _ in range(20):  # up to ~10s — menu-driven file pickers can be slow
        time.sleep(0.5)
        file_input = _find_new_file_input(driver, exclude=file_inputs_before)
        if file_input is not None:
            break

    if file_input is None:
        # Last-ditch: accept ANY file input in the DOM even if it existed
        # before (some Gemini builds reuse a hidden input).
        all_inputs = _all_file_inputs()
        if all_inputs:
            file_input = all_inputs[0]
            log.info("  Falling back to pre-existing <input type=file>.")

    if file_input is None:
        log.error(
            "No <input type='file'> found after the full upload-menu flow. "
            "Gemini's UI has changed — re-run with --diagnostic and inspect "
            "snapshots/*_upload_after_menu_item_click/ for the live DOM."
        )
        _diag_snapshot(driver, "upload_no_file_input")
        return False

    return _send_file_to_input(file_input, abs_path)


def _find_new_file_input(driver, exclude):
    """Return an <input type=file> that wasn't in the *exclude* list."""
    try:
        current = driver.find_elements(By.CSS_SELECTOR, 'input[type="file"]')
    except (TimeoutException, WebDriverException):
        return None
    excl_ids = {id(e) for e in exclude}
    for el in current:
        if id(el) in excl_ids:
            continue
        return el
    # If we can't match by Python id (Selenium may return fresh wrappers for
    # the same DOM element), treat "new count > old count" as "something new".
    if len(current) > len(exclude):
        return current[-1]
    return None


def _send_file_to_input(file_input, abs_path: str) -> bool:
    """Hand an absolute path to a <input type=file> via send_keys."""
    try:
        file_input.send_keys(abs_path)
        time.sleep(3)  # let Gemini's UI render the thumbnail / chip
        log.info(f"  Image attached via file input: {abs_path}")
        return True
    except (TimeoutException, WebDriverException) as exc:
        log.warning("  upload_image: send_keys failed: %s", exc.__class__.__name__)
        return False
    except Exception as exc:
        log.error("  upload_image: unexpected error: %s", exc)
        return False


# JS: locate the latest response container element (for image extraction)
_JS_FIND_LATEST_RESPONSE_CONTAINER = """
// Returns the DOM element of the LAST model response container, or null.

var modelResponses = document.querySelectorAll('model-response');
if (modelResponses.length) return modelResponses[modelResponses.length - 1];

var msgs = document.querySelectorAll('message-content');
if (msgs.length) return msgs[msgs.length - 1];

var modelMsgs = document.querySelectorAll(
    '[data-message-author-role="model"], [data-author-role="model"], ' +
    '[data-message-role="model"]'
);
if (modelMsgs.length) return modelMsgs[modelMsgs.length - 1];

var turns = document.querySelectorAll(
    '[class*="turn"], [class*="Turn"], [class*="conversation-turn"], ' +
    'chat-message, response-container'
);
for (var i = turns.length - 1; i >= 0; i--) {
    var cls = (turns[i].className || '').toLowerCase();
    if (cls.indexOf('user') !== -1) continue;
    var txt = turns[i].textContent || '';
    if (txt.length > 20) return turns[i];
}

var articles = document.querySelectorAll('[role="article"]');
if (articles.length) return articles[articles.length - 1];

return null;
"""


def _find_latest_response_container(driver: uc.Chrome):
    """Return the DOM element of the latest model response, or None."""
    try:
        return driver.execute_script(_JS_FIND_LATEST_RESPONSE_CONTAINER)
    except (TimeoutException, WebDriverException) as exc:
        log.warning(f"  _find_latest_response_container failed: {exc.__class__.__name__}")
        return None
    except Exception:
        return None


def download_generated_images(
    driver: uc.Chrome,
    response_container,
    save_dir: str,
) -> list:
    """Extract images from the response container and save them to disk.

    Primary extraction path is a <canvas>.drawImage + toDataURL round-trip,
    which reads pixel data from the already-loaded image. This works for
    blob: URLs even after Gemini has revoked them, and is faster/more reliable
    than a post-hoc fetch of the src.

    When the canvas gets tainted (cross-origin <img> without CORS headers),
    toDataURL throws SecurityError and we fall back to an in-browser fetch of
    the src URL — which still runs in the authenticated Gemini session and
    so usually succeeds for googleusercontent.com sources.

    Also pierces shadow roots, because Gemini's generated-image component
    can embed the <img> inside a closed/open shadow DOM that
    querySelectorAll('img') on the container alone misses.
    """

    js_fetch_images = """
    var container = arguments[0] || document.body;

    // ── Collect <img> elements, piercing shadow roots ──────────────
    function collectImgs(root, out, depth) {
        if (!root || depth > 8) return;
        try {
            if (root.querySelectorAll) {
                var imgs = root.querySelectorAll('img');
                for (var i = 0; i < imgs.length; i++) out.push(imgs[i]);
            }
        } catch (_) {}
        try {
            var all = root.querySelectorAll ? root.querySelectorAll('*') : [];
            for (var j = 0; j < all.length; j++) {
                if (all[j].shadowRoot) collectImgs(all[j].shadowRoot, out, depth + 1);
            }
        } catch (_) {}
    }

    var all = [];
    collectImgs(container, all, 0);

    // De-dup (the same img can surface twice if a wrapper also exposes it).
    var seen = new Set();
    var unique = [];
    for (var k = 0; k < all.length; k++) {
        var im = all[k];
        var key = (im.currentSrc || im.src || '') + '|' +
                  (im.naturalWidth || 0) + 'x' + (im.naturalHeight || 0);
        if (seen.has(key)) continue;
        seen.add(key);
        unique.push(im);
    }

    // ── Filter to probable generated-output images ─────────────────
    var candidates = [];
    for (var m = 0; m < unique.length; m++) {
        var img = unique[m];
        var src = (img.currentSrc || img.src || '').toLowerCase();
        if (!src) continue;
        if (src.indexOf('avatar') !== -1) continue;
        if (src.indexOf('favicon') !== -1) continue;
        if (src.indexOf('sparkle') !== -1) continue;
        if (src.indexOf('.svg') !== -1 && src.indexOf('blob:') === -1) continue;
        var nw = img.naturalWidth || 0;
        var nh = img.naturalHeight || 0;
        var dw = img.width || 0;
        var dh = img.height || 0;
        // Accept if natural size is respectable OR displayed size is.
        if (Math.max(nw, dw) < 150 || Math.max(nh, dh) < 150) continue;
        candidates.push(img);
    }

    // ── Extract each candidate: canvas first, then fetch ──────────
    function extractOne(img) {
        return new Promise(function(resolve) {
            var extracted = null;

            // Attempt 1: canvas.drawImage → toDataURL
            try {
                var nw = img.naturalWidth || img.width;
                var nh = img.naturalHeight || img.height;
                if (nw > 0 && nh > 0) {
                    var canvas = document.createElement('canvas');
                    canvas.width = nw;
                    canvas.height = nh;
                    var ctx = canvas.getContext('2d');
                    ctx.drawImage(img, 0, 0, nw, nh);
                    extracted = canvas.toDataURL('image/png');
                }
            } catch (canvasErr) {
                // Likely SecurityError from cross-origin taint; fall through.
            }

            if (extracted && extracted.length > 200) {
                resolve({ data: extracted, src: img.currentSrc || img.src, how: 'canvas' });
                return;
            }

            // Attempt 2: fetch the URL within the authenticated session
            var url = img.currentSrc || img.src;
            if (!url) { resolve(null); return; }

            fetch(url, { credentials: 'include' })
                .then(function(r) {
                    if (!r.ok) throw new Error('http ' + r.status);
                    return r.blob();
                })
                .then(function(blob) {
                    return new Promise(function(res, rej) {
                        var reader = new FileReader();
                        reader.onloadend = function() { res(reader.result); };
                        reader.onerror = rej;
                        reader.readAsDataURL(blob);
                    });
                })
                .then(function(dataUrl) {
                    resolve({ data: dataUrl, src: url, how: 'fetch' });
                })
                .catch(function(err) {
                    resolve({ data: null, src: url, how: 'failed',
                              error: (err && err.message) || String(err) });
                });
        });
    }

    var promises = candidates.map(extractOne);
    return Promise.all(promises).then(function(results) {
        return {
            total_imgs: unique.length,
            candidate_count: candidates.length,
            results: results
        };
    });
    """

    log.info("Checking response for generated images...")

    try:
        payload = driver.execute_script(js_fetch_images, response_container)
    except (TimeoutException, WebDriverException) as exc:
        log.warning(f"  download_generated_images: JS error: {exc.__class__.__name__}")
        return []
    except Exception as exc:
        log.warning(f"  download_generated_images: unexpected error: {exc}")
        return []

    if not isinstance(payload, dict):
        # Older return shape or unexpected result — treat as empty.
        log.warning(
            f"  download_generated_images: unexpected JS payload type: {type(payload).__name__}"
        )
        return []

    total_imgs = payload.get("total_imgs", 0)
    candidate_count = payload.get("candidate_count", 0)
    results = payload.get("results") or []

    log.info(
        f"  Image scan: {total_imgs} <img> total, "
        f"{candidate_count} passed size/URL filter, "
        f"{sum(1 for r in results if r and r.get('data'))} extracted."
    )

    saved_paths: list = []
    if not results:
        return saved_paths

    os.makedirs(save_dir, exist_ok=True)

    for idx, result in enumerate(results):
        if not result:
            continue

        how = result.get("how", "?")
        src = result.get("src", "")
        err = result.get("error")
        b64_str = result.get("data")

        if not b64_str:
            log.warning(
                f"  Image #{idx}: extraction failed via {how} "
                f"(src={src[:80] if src else '-'}, err={err})"
            )
            continue

        ext = "png"
        if isinstance(b64_str, str) and b64_str.startswith("data:"):
            header, _, payload_b64 = b64_str.partition(",")
            b64_str = payload_b64
            mime_match = re.search(r"data:image/([a-zA-Z0-9+.-]+)", header)
            if mime_match:
                raw_ext = mime_match.group(1).lower()
                if raw_ext == "jpeg":
                    ext = "jpg"
                elif raw_ext == "svg+xml":
                    ext = "svg"
                else:
                    ext = raw_ext

        try:
            img_data = base64.b64decode(b64_str)
        except Exception as exc:
            log.error(f"  Image #{idx}: base64 decode failed: {exc}")
            continue

        if len(img_data) < 200:
            log.warning(
                f"  Image #{idx}: decoded payload only {len(img_data)} bytes — skipping."
            )
            continue

        filename = f"gemini_generated_{int(time.time())}_{idx}.{ext}"
        filepath = os.path.join(save_dir, filename)

        try:
            with open(filepath, "wb") as f:
                f.write(img_data)
        except OSError as exc:
            log.error(f"  Image #{idx}: write failed: {exc}")
            continue

        saved_paths.append(filepath)
        log.info(f"  Saved generated image via {how}: {filepath} ({len(img_data)} bytes)")

    return saved_paths


# ── GeminiSession (Python API) ──────────────────────────────────────────────

class GeminiSession:
    """
    Context-managed Gemini session for use as a Python library.

        with GeminiSession() as g:
            print(g.prompt("Hello"))
            print(g.prompt("Follow-up question"))
    """

    def __init__(
        self,
        cookie_file: str = DEFAULT_COOKIE_FILE,
        profile_dir: Optional[str] = None,
        chrome_major: Optional[int] = None,
        headless: bool = False,
        verbose: bool = False,
        diagnostic: bool = False,
        diagnostic_dir: Optional[str] = None,
    ):
        self.cookie_file = cookie_file
        self.profile_dir = profile_dir
        self.chrome_major = chrome_major
        self.headless = headless
        self.verbose = verbose
        self.diagnostic = diagnostic
        self.diagnostic_dir = diagnostic_dir
        self._driver: Optional[uc.Chrome] = None

    def __enter__(self) -> "GeminiSession":
        self.start()
        return self

    def __exit__(self, exc_type, exc_value, exc_tb) -> None:
        # If we're exiting due to an exception in diagnostic mode, capture a
        # final snapshot and record the traceback before tearing down.
        if exc_value is not None and self._driver is not None:
            try:
                _diag_snapshot(self._driver, "session_exit_exception", exc=exc_value)
            except Exception:
                pass
        self.stop()

    def start(self) -> None:
        """Launch browser and log in."""
        # Activate diagnostic mode before doing anything else so init_driver
        # can observe the flag and request browser/performance logging.
        if self.diagnostic:
            _enable_diagnostic_mode(base_dir=self.diagnostic_dir)
        if self.verbose:
            _enable_console_logging()
        try:
            self._driver = init_driver(
                chrome_major=self.chrome_major,
                profile_dir=self.profile_dir,
                headless=self.headless,
            )
        except Exception as exc:
            log.error("init_driver failed: %s", exc)
            log.debug("init_driver traceback:\n%s", traceback.format_exc())
            raise
        try:
            gemini_login(self._driver, cookie_file=self.cookie_file, verbose=self.verbose)
        except Exception as exc:
            log.error("gemini_login failed: %s", exc)
            log.debug("gemini_login traceback:\n%s", traceback.format_exc())
            try:
                _diag_snapshot(self._driver, "start_login_exception", exc=exc)
            except Exception:
                pass
            raise

    def stop(self) -> None:
        """Close browser and clean up ephemeral profile."""
        if self._driver:
            quit_driver(self._driver)
            self._driver = None

    def prompt(
        self,
        text: str,
        new_chat: bool = True,
        image_path: Optional[str] = None,
        save_images_dir: Optional[str] = None,
    ) -> str:
        """
        Send a prompt and return the response text.

        Args:
            text:            The prompt string.
            new_chat:        If True, navigate to a fresh Gemini chat first
                             (avoids context bleed between prompts).
            image_path:      Optional local image file to attach to this prompt.
            save_images_dir: Optional directory to save images that appear in
                             the response (None disables image download).
        """
        if self._driver is None:
            raise RuntimeError("Session not started. Use `with GeminiSession()` or call .start().")
        if new_chat:
            self._driver.get(GEMINI_URL)
            # Wait for the input element to actually appear and be ready
            for _ in range(15):  # up to ~15 seconds
                time.sleep(1)
                if _find_input(self._driver):
                    time.sleep(0.5)  # brief extra settle
                    break
            else:
                log.warning("Input not found after navigation — proceeding anyway")
        return send_prompt(
            self._driver,
            text,
            image_path=image_path,
            save_images_dir=save_images_dir,
        )


# ── Checkpoint (batch mode) ─────────────────────────────────────────────────

def load_checkpoint() -> dict:
    if os.path.exists(CHECKPOINT_FILE):
        try:
            with open(CHECKPOINT_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"results": {}}


def save_checkpoint(results: dict) -> None:
    with open(CHECKPOINT_FILE, "w", encoding="utf-8") as f:
        json.dump({"results": results}, f, ensure_ascii=False, indent=2)


# ── Batch mode ───────────────────────────────────────────────────────────────

def run_batch(
    prompts_file: str,
    output_file: str,
    chrome_major: Optional[int] = None,
    resume: bool = True,
    profile_dir: Optional[str] = None,
    cookie_file: str = DEFAULT_COOKIE_FILE,
    diagnostic: bool = False,
) -> None:
    if diagnostic:
        _enable_diagnostic_mode()
    _enable_console_logging()

    with open(prompts_file, "r", encoding="utf-8") as f:
        prompts = [line.strip() for line in f if line.strip()]

    log.info(f"Loaded {len(prompts)} prompts from {prompts_file}")

    checkpoint = load_checkpoint() if resume else {"results": {}}
    results: dict[str, str] = checkpoint.get("results", {})

    driver = init_driver(
        chrome_major=chrome_major,
        profile_dir=profile_dir or DEFAULT_PERSISTENT_PROFILE,
    )

    try:
        gemini_login(driver, cookie_file=cookie_file, verbose=True)

        for idx, prompt in enumerate(prompts):
            key = str(idx)
            if resume and key in results:
                log.info(f"[{idx+1}/{len(prompts)}] Skipping (cached): {prompt[:60]}...")
                continue

            log.info(f"[{idx+1}/{len(prompts)}] Sending: {prompt[:80]}...")

            driver.get(GEMINI_URL)
            time.sleep(2)

            response = send_prompt(driver, prompt)

            if response:
                log.info(f"  ✓ Got response ({len(response)} chars)")
            else:
                log.warning(f"  ✗ Empty response for prompt {idx+1}")

            results[key] = response
            save_checkpoint(results)
            _write_results(prompts, results, output_file)

            delay = random.uniform(BETWEEN_PROMPTS_MIN, BETWEEN_PROMPTS_MAX)
            time.sleep(delay)

    except KeyboardInterrupt:
        log.info("Interrupted. Progress saved — re-run with --resume.")
    finally:
        quit_driver(driver)

    _write_results(prompts, results, output_file)
    log.info(f"Done. Results saved to: {os.path.abspath(output_file)}")


def _write_results(prompts: list[str], results: dict[str, str], path: str) -> None:
    output = []
    for idx, prompt in enumerate(prompts):
        output.append({
            "index": idx,
            "prompt": prompt,
            "response": results.get(str(idx), ""),
        })
    with open(path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)


# ── Single prompt (CLI callable) ─────────────────────────────────────────────

def run_single(
    prompt: str,
    chrome_major: Optional[int] = None,
    profile_dir: Optional[str] = None,
    cookie_file: str = DEFAULT_COOKIE_FILE,
    verbose: bool = False,
    image_path: Optional[str] = None,
    save_images_dir: Optional[str] = None,
    pause_before_prompt: bool = False,
    diagnostic: bool = False,
) -> str:
    """
    Send a single prompt, return the response text.

    In verbose mode, prints banners to stderr.
    Always prints the raw response to stdout (for capture by callers).

    Args:
        image_path:      Optional local image to attach to the prompt.
        save_images_dir: Optional directory to save any generated images.
        pause_before_prompt: If True, wait for ENTER after login before sending prompt.
    """
    if diagnostic:
        _enable_diagnostic_mode()
    if verbose:
        _enable_console_logging()

    try:
        driver = init_driver(
            chrome_major=chrome_major,
            profile_dir=profile_dir or DEFAULT_PERSISTENT_PROFILE,
        )
    except Exception as exc:
        log.error("init_driver failed: %s", exc)
        log.debug("init_driver traceback:\n%s", traceback.format_exc())
        raise
    try:
        try:
            gemini_login(driver, cookie_file=cookie_file, verbose=verbose)
        except Exception as exc:
            _diag_snapshot(driver, "run_single_login_exception", exc=exc)
            raise

        if pause_before_prompt:
            try:
                _print_stderr("")
                _print_stderr("=" * 60)
                _print_stderr("  PAUSED — Browser is open. Sign in if needed,")
                _print_stderr("  then press ENTER to continue...")
                _print_stderr("=" * 60)
                _print_stderr("")
                input()
            except (EOFError, OSError):
                _print_stderr("  (non-TTY mode — continuing without pause)")

        log.info(f"Sending prompt: {prompt[:80]}...")
        try:
            response = send_prompt(
                driver,
                prompt,
                image_path=image_path,
                save_images_dir=save_images_dir,
            )
        except Exception as exc:
            log.error("send_prompt raised: %s", exc)
            log.debug("send_prompt traceback:\n%s", traceback.format_exc())
            _diag_snapshot(driver, "run_single_send_exception", exc=exc)
            raise

        if response:
            sys.stdout.write(response)
            sys.stdout.write("\n")
            sys.stdout.flush()
        else:
            if verbose:
                _print_stderr("  No response captured.")
            sys.exit(1)

        return response

    except KeyboardInterrupt:
        log.info("Interrupted.")
        sys.exit(130)
    finally:
        quit_driver(driver)


# ── Login-only mode ──────────────────────────────────────────────────────────

def run_login(
    chrome_major: Optional[int] = None,
    profile_dir: Optional[str] = None,
    cookie_file: str = DEFAULT_COOKIE_FILE,
    force: bool = False,
    diagnostic: bool = False,
) -> None:
    """Open browser, wait for login, save cookies, then exit."""
    if diagnostic:
        _enable_diagnostic_mode()
    _enable_console_logging()

    if force and os.path.exists(cookie_file):
        os.remove(cookie_file)
        log.info(f"Removed old cookie file: {cookie_file}")

    # For login mode, use a persistent profile so the login sticks
    persistent_profile = profile_dir or os.path.join(
        os.path.expanduser("~"), ".gemini_tool_profile"
    )
    driver = init_driver(chrome_major=chrome_major, profile_dir=persistent_profile)
    try:
        gemini_login(driver, cookie_file=cookie_file, verbose=True)
        _print_stderr("")
        _print_stderr("  ✓ Session saved. You can now run prompts without logging in.")
        _print_stderr(f"    Cookie file: {cookie_file}")
        _print_stderr("")
    finally:
        try:
            driver.quit()
        except Exception:
            pass


# ── Interactive REPL mode ─────────────────────────────────────────────────

DEFAULT_PERSISTENT_PROFILE = os.path.join(
    os.path.expanduser("~"), ".gemini_tool_profile"
)


def run_interactive(
    chrome_major: Optional[int] = None,
    profile_dir: Optional[str] = None,
    cookie_file: str = DEFAULT_COOKIE_FILE,
    save_images_dir: Optional[str] = None,
    diagnostic: bool = False,
) -> None:
    """
    Interactive REPL: keeps the browser open across successive prompts.

    On first launch (no saved cookies), automatically opens the browser and
    prompts the user to log in.  Cookies are saved so future runs skip login.

    Special commands:
        /new   — navigate to a fresh Gemini chat
        /quit  — exit cleanly
        Ctrl+C — same as /quit
    """
    if diagnostic:
        _enable_diagnostic_mode()
    _enable_console_logging()

    # Use a persistent profile so the browser session survives between runs
    persistent_profile = profile_dir or DEFAULT_PERSISTENT_PROFILE

    # ── First-run detection ─────────────────────────────────────────
    cookie_path = Path(cookie_file)
    is_first_run = not cookie_path.exists()
    if is_first_run:
        _print_stderr("")
        _print_stderr("=" * 60)
        _print_stderr("  FIRST RUN — login required")
        _print_stderr("  A browser window will open.  Please log in to your")
        _print_stderr("  Google account.  Your session will be saved locally")
        _print_stderr(f"  to {cookie_file}")
        _print_stderr("  so you won't need to log in again.")
        _print_stderr("=" * 60)
        _print_stderr("")

    driver = init_driver(chrome_major=chrome_major, profile_dir=persistent_profile)

    try:
        gemini_login(driver, cookie_file=cookie_file, verbose=True)

        _print_stderr("")
        _print_stderr("  ✓ Gemini session ready.  Browser will stay open.")
        _print_stderr("    Type prompts below.  Commands: /new  /image <path>  /quit")
        _print_stderr("")

        prompt_number = 0
        next_image: Optional[str] = None
        while True:
            try:
                prompt = input("gemini> ").strip()
            except (EOFError, KeyboardInterrupt):
                _print_stderr("\n  Goodbye.")
                break

            if not prompt:
                continue

            # ── Special commands ────────────────────────────────────
            if prompt.lower() in ("/quit", "/exit", "/q"):
                _print_stderr("  Goodbye.")
                break
            if prompt.lower() in ("/new", "/reset", "/clear"):
                _print_stderr("  Starting a fresh chat...")
                driver.get(GEMINI_URL)
                time.sleep(2)
                _print_stderr("  ✓ New chat ready.")
                continue
            if prompt.lower().startswith("/image"):
                parts = prompt.split(None, 1)
                if len(parts) < 2 or not parts[1].strip():
                    next_image = None
                    _print_stderr("  Cleared pending image attachment.")
                else:
                    candidate = parts[1].strip().strip('"').strip("'")
                    if not os.path.exists(candidate):
                        _print_stderr(f"  ✗ Image not found: {candidate}")
                    else:
                        next_image = candidate
                        _print_stderr(
                            f"  Next prompt will include image: {next_image}"
                        )
                continue

            # ── Multi-line input: if the line ends with '\', keep reading
            while prompt.endswith("\\"):
                prompt = prompt[:-1] + "\n"
                try:
                    continuation = input("...    ")
                except (EOFError, KeyboardInterrupt):
                    break
                prompt += continuation

            prompt_number += 1
            log.info(f"[interactive #{prompt_number}] Sending: {prompt[:80]}...")

            response = send_prompt(
                driver,
                prompt,
                image_path=next_image,
                save_images_dir=save_images_dir,
            )
            next_image = None  # reset after sending
            if response:
                # Print response to stdout (capturable) with a visual separator
                _print_stderr(f"  ── response ({len(response)} chars) ──")
                sys.stdout.write(response)
                sys.stdout.write("\n")
                sys.stdout.flush()
                _print_stderr("")
            else:
                _print_stderr("  ✗ No response captured.")
                _print_stderr("")

    except Exception as exc:
        log.error(f"Interactive session error: {exc}")
        traceback.print_exc(file=sys.stderr)
    finally:
        _print_stderr("  Closing browser...")
        quit_driver(driver)


# ── CLI ──────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Send prompts to Google Gemini and capture responses.",
        epilog=(
            "Examples:\n"
            "  python gemini_tool.py -i                   # interactive REPL (recommended)\n"
            "  python gemini_tool.py --login               # first-time login only\n"
            "  python gemini_tool.py 'Explain quicksort'   # single prompt\n"
            "  python gemini_tool.py 'Hello' --verbose     # with status output\n"
            "  python gemini_tool.py --batch prompts.txt   # batch mode\n"
            "  python gemini_tool.py 'Hello' --diagnostic  # capture forensic log of the run\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "prompt", nargs="?", default=None,
        help="Single prompt to send. Response is printed to stdout.",
    )
    p.add_argument(
        "--interactive", "-i", action="store_true",
        help="Interactive REPL: keep browser open and accept successive prompts.",
    )
    p.add_argument(
        "--login", action="store_true",
        help="Login-only mode: open browser, wait for login, save cookies, exit.",
    )
    p.add_argument(
        "--force", action="store_true",
        help="With --login: delete existing cookies and force a fresh login.",
    )
    p.add_argument(
        "--batch", default=None,
        help="Path to a text file with one prompt per line.",
    )
    p.add_argument(
        "--output", default="gemini_results.json",
        help="Output JSON file for batch results.",
    )
    p.add_argument(
        "--chrome-major", type=int, default=None,
        help="Pin Chrome major version (e.g. 124).",
    )
    p.add_argument(
        "--resume", action="store_true", default=True,
        help="Resume from checkpoint in batch mode (default: on).",
    )
    p.add_argument(
        "--no-resume", dest="resume", action="store_false",
        help="Ignore checkpoint and start fresh.",
    )
    p.add_argument(
        "--profile-dir", default=None,
        help="Chrome profile directory. If omitted, an ephemeral temp dir is used.",
    )
    p.add_argument(
        "--cookie-file", default=DEFAULT_COOKIE_FILE,
        help=f"Path to cookie JSON file (default: {DEFAULT_COOKIE_FILE}).",
    )
    p.add_argument(
        "--verbose", "-v", action="store_true",
        help="Show status banners on stderr (auto-enabled for TTY).",
    )
    p.add_argument(
        "--pause", "-p", action="store_true",
        help="Pause after login, wait for ENTER before sending prompt.",
    )
    p.add_argument(
        "--stdin", action="store_true",
        help="Read prompt from stdin (avoids OS command-line length limits).",
    )
    p.add_argument(
        "--image",
        type=str,
        default=None,
        help="Path to a local image file to upload with the prompt.",
    )
    p.add_argument(
        "--save-images-dir",
        type=str,
        default=None,
        help=(
            "Directory to save images that appear in the response. If omitted, "
            "generated images are not downloaded. Use '.' for current directory."
        ),
    )
    p.add_argument(
        "--diagnostic", "-d", action="store_true",
        help=(
            "Enable diagnostic mode: writes a timestamped directory under "
            "./diagnostics/ containing a DEBUG-level log, environment manifest, "
            "driver info, and per-phase snapshots (page HTML, screenshot, cookies, "
            "browser console, performance/CDP log) — use this to investigate why "
            "a run is failing."
        ),
    )
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()

    verbose = args.verbose or _is_verbose_mode()

    # Resolve prompt: CLI arg, --stdin, or auto-detect piped stdin
    prompt = args.prompt
    if args.stdin or (not prompt and not args.login and not args.batch
                      and not args.interactive and not sys.stdin.isatty()):
        prompt = sys.stdin.read().strip()

    # Activate diagnostic mode as early as possible so driver init picks it up.
    if args.diagnostic:
        _enable_diagnostic_mode()

    if args.interactive:
        run_interactive(
            chrome_major=args.chrome_major,
            profile_dir=args.profile_dir,
            cookie_file=args.cookie_file,
            save_images_dir=args.save_images_dir,
            diagnostic=args.diagnostic,
        )
    elif args.login:
        run_login(
            chrome_major=args.chrome_major,
            profile_dir=args.profile_dir,
            cookie_file=args.cookie_file,
            force=args.force,
            diagnostic=args.diagnostic,
        )
    elif args.batch:
        run_batch(
            prompts_file=args.batch,
            output_file=args.output,
            chrome_major=args.chrome_major,
            resume=args.resume,
            profile_dir=args.profile_dir,
            cookie_file=args.cookie_file,
            diagnostic=args.diagnostic,
        )
    elif prompt:
        run_single(
            prompt,
            chrome_major=args.chrome_major,
            profile_dir=args.profile_dir,
            cookie_file=args.cookie_file,
            verbose=verbose,
            image_path=args.image,
            save_images_dir=args.save_images_dir,
            pause_before_prompt=args.pause,
            diagnostic=args.diagnostic,
        )
    else:
        print("Provide a prompt, use -i (interactive), --login, or --batch. Run with -h for help.",
              file=sys.stderr)
        sys.exit(1)