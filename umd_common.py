"""
Shared helpers for the UMD campus map scrapers.

Both scrape_umd_buildings.py and scrape_umd_disturbances.py import this file,
so it must sit in the same folder as them (repo root).

What lives here
  * logging setup + GitHub Actions ::warning:: annotations
  * HTTP GET with retries, browser-like headers and per-request log lines
  * debug dumps (raw pages / reports) written to ./debug/ (upload as an artifact)
  * a Gemini wrapper that
      - sends as FEW requests as possible (hard budget per run),
      - caches every answer on disk (./cache/gemini_cache.json) keyed by a hash
        of the exact prompt, so unchanged input costs 0 requests,
      - retries 429/5xx politely and stops early when the daily quota is gone,
      - never raises: callers get None and fall back gracefully.
"""

import hashlib
import json
import logging
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
DEBUG_DIR = ROOT / "debug"
CACHE_DIR = ROOT / "cache"
GEMINI_CACHE_FILE = CACHE_DIR / "gemini_cache.json"

CAMPUS_TZ = ZoneInfo("America/New_York")
CAMPUS_BBOX = (38.974, -76.960, 39.001, -76.925)  # (S, W, N, E)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36 UMDCampusMapBot/2.0"
)

# ----------------------------------------------------------------------------
# Logging
# ----------------------------------------------------------------------------


def setup_logging(name="umd"):
    level = os.getenv("LOG_LEVEL", "INFO").upper()
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s [%(name)s] %(message)s", "%H:%M:%S")
        )
        root.addHandler(handler)
    root.setLevel(getattr(logging, level, logging.INFO))
    return logging.getLogger(name)


log = setup_logging("common")


def gha_warning(message):
    """Shows up as a yellow annotation on the GitHub Actions run summary."""
    print(f"::warning::{message}", flush=True)


def gha_error(message):
    print(f"::error::{message}", flush=True)


# ----------------------------------------------------------------------------
# Small utilities
# ----------------------------------------------------------------------------


def norm(value):
    """Lower-case, punctuation-free, single-spaced text for comparisons."""
    text = str(value or "").lower().replace("\u2019", "'")
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def valid_coords(lat, lng):
    try:
        return (
            lat is not None
            and lng is not None
            and CAMPUS_BBOX[0] <= float(lat) <= CAMPUS_BBOX[2]
            and CAMPUS_BBOX[1] <= float(lng) <= CAMPUS_BBOX[3]
        )
    except (ValueError, TypeError):
        return False


def distance_m(a, b):
    dlat = (a[0] - b[0]) * 111_000
    dlng = (a[1] - b[1]) * 111_000 * math.cos(math.radians(a[0]))
    return math.hypot(dlat, dlng)


def now_et():
    return datetime.now(CAMPUS_TZ)


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception as err:  # corrupt file etc.
        log.warning("Could not read %s: %s", path, err)
        return default


def save_json_atomic(path, data, indent=2):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=indent, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def debug_dump(name, content, force=False):
    """
    Write raw material to ./debug/. Always on for failures (force=True), otherwise
    only when DEBUG_DUMP=1. Upload ./debug as a workflow artifact to inspect it.
    """
    if not force and os.getenv("DEBUG_DUMP", "").lower() not in ("1", "true", "yes"):
        return None
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        path = DEBUG_DIR / name
        if isinstance(content, (dict, list)):
            path.write_text(json.dumps(content, indent=2, ensure_ascii=False), encoding="utf-8")
        else:
            path.write_text(str(content)[:1_500_000], encoding="utf-8")
        log.info("debug dump written: %s", path.relative_to(ROOT))
        return path
    except Exception as err:
        log.warning("debug dump failed (%s): %s", name, err)
        return None


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------


def http_get(url, *, timeout=25, retries=3, label=None, headers=None):
    """
    GET with retries. Returns the Response (status < 400) or None.
    Logs status, final URL, size and elapsed time for every attempt so that a
    failing source is obvious in the Actions log.
    """
    label = label or url
    merged = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    merged.update(headers or {})
    for attempt in range(1, retries + 1):
        started = time.time()
        try:
            resp = requests.get(url, headers=merged, timeout=timeout)
            elapsed = time.time() - started
            log.info(
                "[HTTP] %s -> %s | %d bytes | %.1fs | final=%s | attempt %d/%d",
                label, resp.status_code, len(resp.content), elapsed, resp.url, attempt, retries,
            )
            if resp.status_code < 400:
                return resp
            if resp.status_code in (403, 401):
                log.warning("[HTTP] %s refused access (%s). Body starts: %r",
                            label, resp.status_code, resp.text[:200])
                debug_dump(f"http_{resp.status_code}_{re.sub(r'[^a-z0-9]+', '_', label.lower())}.html",
                           resp.text, force=True)
                return None
            if resp.status_code not in (429, 500, 502, 503, 504):
                return None
        except requests.RequestException as err:
            log.warning("[HTTP] %s failed: %s (attempt %d/%d)", label, err, attempt, retries)
        time.sleep(min(2 ** attempt, 10))
    return None


# ----------------------------------------------------------------------------
# Gemini (free tier friendly)
# ----------------------------------------------------------------------------


def parse_json_loose(text):
    """Parse JSON that may be wrapped in code fences or have stray prose around it."""
    if text is None:
        return None
    raw = str(text).strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        return json.loads(raw)
    except Exception:
        pass
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start, end = raw.find(open_ch), raw.rfind(close_ch)
        if start != -1 and end > start:
            try:
                return json.loads(raw[start:end + 1])
            except Exception:
                continue
    return None


class Gemini:
    """
    Minimal, defensive Gemini client.

    Environment
      GEMINI_API_KEY        required for any call (otherwise every call returns None)
      GEMINI_MODEL          default gemini-3.5-flash-lite
      GEMINI_MAX_REQUESTS   hard cap of HTTP requests per script run (default 4)
      GEMINI_DISABLE=1      skip Gemini entirely (cache hits are still used)
    """

    def __init__(self, script_name="script"):
        self.script = script_name
        self.key = os.getenv("GEMINI_API_KEY", "").strip()
        self.model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
        self.max_requests = int(os.getenv("GEMINI_MAX_REQUESTS", "4"))
        self.requests_made = 0
        self.cache_hits = 0
        self.failures = 0
        self.disabled_reason = None
        if os.getenv("GEMINI_DISABLE", "").lower() in ("1", "true", "yes"):
            self.disabled_reason = "GEMINI_DISABLE is set"
        elif not self.key:
            self.disabled_reason = "GEMINI_API_KEY is not set"
        self.cache = load_json(GEMINI_CACHE_FILE, {})
        if not isinstance(self.cache, dict):
            self.cache = {}
        self._dirty = False
        self._client_obj = None
        log.info("[GEMINI] model=%s budget=%d cache_entries=%d%s",
                 self.model, self.max_requests, len(self.cache),
                 f" DISABLED ({self.disabled_reason})" if self.disabled_reason else "")

    # -- internals ---------------------------------------------------------

    def _redact(self, text):
        text = str(text)
        return text.replace(self.key, "[REDACTED]") if self.key else text

    def _client(self):
        if self._client_obj is None:
            from google import genai  # imported lazily so the scripts run without the SDK
            self._client_obj = genai.Client(api_key=self.key)
        return self._client_obj

    @staticmethod
    def _cache_key(model, task, prompt):
        return hashlib.sha256(f"{model}\n{task}\n{prompt}".encode("utf-8")).hexdigest()[:40]

    # -- public ------------------------------------------------------------

    def ask_json(self, task, prompt, ttl_days=30):
        """
        Returns parsed JSON (dict/list) or None. `task` is only a label for logs
        and cache separation. Identical prompt => cache hit => 0 requests.
        """
        key = self._cache_key(self.model, task, prompt)
        hit = self.cache.get(key)
        if hit and time.time() - hit.get("ts", 0) < ttl_days * 86400:
            self.cache_hits += 1
            log.info("[GEMINI] %s: cache hit (0 requests used)", task)
            return hit.get("data")

        if self.disabled_reason:
            log.warning("[GEMINI] %s skipped: %s", task, self.disabled_reason)
            return None

        from_types = None
        for attempt in range(1, 4):
            if self.requests_made >= self.max_requests:
                log.warning("[GEMINI] %s skipped: request budget (%d) exhausted",
                            task, self.max_requests)
                return None
            try:
                if from_types is None:
                    from google.genai import types as from_types  # noqa: N813
                self.requests_made += 1
                started = time.time()
                result = self._client().models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=from_types.GenerateContentConfig(
                        temperature=0,
                        response_mime_type="application/json",
                    ),
                )
                text = getattr(result, "text", None)
                data = parse_json_loose(text)
                log.info("[GEMINI] %s: ok in %.1fs (request %d/%d, %d chars returned)",
                         task, time.time() - started, self.requests_made,
                         self.max_requests, len(text or ""))
                if data is None:
                    self.failures += 1
                    log.warning("[GEMINI] %s: response was not valid JSON. First 300 chars: %r",
                                task, (text or "")[:300])
                    debug_dump(f"gemini_bad_json_{task}.txt", text or "", force=True)
                    return None
                self.cache[key] = {"ts": time.time(), "task": task, "data": data}
                self._dirty = True
                return data
            except Exception as err:  # SDK raises google.genai.errors.APIError subclasses
                self.failures += 1
                code = getattr(err, "code", None) or getattr(err, "status_code", None)
                message = self._redact(getattr(err, "message", None) or err)
                log.warning("[GEMINI] %s failed (code=%s, attempt %d/3): %s",
                            task, code, attempt, message[:400])
                lowered = message.lower()
                if code == 429 and ("perday" in lowered or "per day" in lowered or "daily" in lowered):
                    self.disabled_reason = "daily free-tier quota exhausted"
                    gha_warning("Gemini daily quota exhausted; continuing without Gemini")
                    return None
                if code in (400, 401, 403, 404):
                    # bad key / model name / request: retrying cannot help
                    self.disabled_reason = f"non-retryable error {code}"
                    gha_warning(f"Gemini error {code}: {message[:200]}")
                    return None
                wait = 8 * attempt
                match = re.search(r"retry(?:\s+in|Delay\"?:\s*\")\s*([\d.]+)\s*s", message, re.I)
                if match:
                    wait = min(float(match.group(1)) + 1, 60)
                if attempt < 3:
                    log.info("[GEMINI] waiting %.0fs before retry", wait)
                    time.sleep(wait)
        return None

    def save(self):
        if not self._dirty:
            return
        # keep the cache small: newest 200 entries
        items = sorted(self.cache.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True)[:200]
        self.cache = dict(items)
        save_json_atomic(GEMINI_CACHE_FILE, self.cache, indent=1)
        log.info("[GEMINI] cache saved (%d entries)", len(self.cache))

    def summary(self):
        return {
            "model": self.model,
            "requests_made": self.requests_made,
            "cache_hits": self.cache_hits,
            "failures": self.failures,
            "disabled_reason": self.disabled_reason,
        }
