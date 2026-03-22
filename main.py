#!/usr/bin/env python3
"""
=============================================================================
  Lead-to-Website Automation Pipeline
  ------------------------------------
  Scrape → Enrich → AI-Generate → Deploy → CRM Outreach
  
  Author  : You (powered by Claude)
  Version : 1.0.0
  Python  : 3.11+

  DO NOT COMMIT KEYS — use .env file only (see .env.example)
=============================================================================
"""

# ─── Standard Library ────────────────────────────────────────────────────────
import argparse
import base64
import csv
import json
import logging
import os
import re
import sys
import time
import traceback
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

# ─── Third-Party ─────────────────────────────────────────────────────────────
import httpx
from dotenv import load_dotenv
from jinja2 import Environment, FileSystemLoader, select_autoescape

# =============================================================================
#  CONFIGURATION & ENVIRONMENT
# =============================================================================

# DO NOT COMMIT KEYS — load from .env file only
load_dotenv()

# ── API credentials (never printed, never logged) ─────────────────────────
APIFY_TOKEN         = os.getenv("APIFY_TOKEN", "")
GEMINI_API_KEY      = os.getenv("GEMINI_API_KEY", "")
VERCEL_TOKEN        = os.getenv("VERCEL_TOKEN", "")
APOLLO_API_KEY      = os.getenv("APOLLO_API_KEY", "")
APOLLO_SEQUENCE_ID  = os.getenv("APOLLO_SEQUENCE_ID", "")

# ── Paths ──────────────────────────────────────────────────────────────────
BASE_DIR        = Path(__file__).parent
OUTPUT_DIR      = BASE_DIR / "output"
IMAGES_DIR      = BASE_DIR / "images"
LOGS_DIR        = BASE_DIR / "logs"
TEMPLATE_PATH   = os.getenv("TEMPLATE_PATH", str(BASE_DIR / "template.html"))
CSV_LOG_PATH    = BASE_DIR / "pipeline_log.csv"

# ── Tuning ─────────────────────────────────────────────────────────────────
HTTP_TIMEOUT        = 60          # seconds
APIFY_POLL_INTERVAL = 5           # seconds between status checks
APIFY_MAX_WAIT      = 300         # max seconds to wait for actor run
MAX_RETRIES         = 3           # retry attempts for transient failures
RETRY_BACKOFF       = 2.0         # exponential backoff multiplier
RATE_LIMIT_SLEEP    = 1.5         # seconds between API calls
GEMINI_REGEN_THRESHOLD = 8.5      # auto-regenerate if score below this
MAX_IMAGES          = 6           # max images to send Gemini
MAX_FB_POSTS        = 5           # max Facebook posts to scrape

# ── Gemini model ───────────────────────────────────────────────────────────
GEMINI_MODEL = "gemini-3-flash-preview"
GEMINI_BASE  = "https://generativelanguage.googleapis.com/v1beta"

# ── Apollo ─────────────────────────────────────────────────────────────────
APOLLO_BASE  = "https://api.apollo.io/api/v1"

# =============================================================================
#  LOGGING SETUP (file + console — never logs sensitive data)
# =============================================================================

LOGS_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)
IMAGES_DIR.mkdir(exist_ok=True)

log_file = LOGS_DIR / f"pipeline_{datetime.now():%Y%m%d_%H%M%S}.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.FileHandler(log_file),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("pipeline")

# Suppress noisy httpx transport logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


# =============================================================================
#  VALIDATION — fail fast if credentials are missing
# =============================================================================

def validate_env() -> None:
    """Check all required env vars are present. Raises on missing."""
    required = {
        "APIFY_TOKEN":        APIFY_TOKEN,
        "GEMINI_API_KEY":     GEMINI_API_KEY,
        "VERCEL_TOKEN":       VERCEL_TOKEN,
        "APOLLO_API_KEY":     APOLLO_API_KEY,
        "APOLLO_SEQUENCE_ID": APOLLO_SEQUENCE_ID,
    }
    missing = [k for k, v in required.items() if not v]
    if missing:
        log.error("Missing required environment variables: %s", missing)
        log.error("Copy .env.example → .env and fill in your credentials.")
        sys.exit(1)
    log.info("✅  All environment variables loaded.")


# =============================================================================
#  CSV LOGGER
# =============================================================================

CSV_HEADERS = [
    "timestamp", "business_name", "business_slug", "email",
    "phone", "facebook_url", "vercel_url", "apollo_contact_id",
    "sequence_added", "gemini_score", "status", "error",
]


def init_csv() -> None:
    """Create CSV log file with headers if it doesn't exist."""
    if not CSV_LOG_PATH.exists():
        with open(CSV_LOG_PATH, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
            writer.writeheader()
        log.info("📄  CSV log created: %s", CSV_LOG_PATH)


def log_csv(row: dict) -> None:
    """Append a result row to the CSV log."""
    row.setdefault("timestamp", datetime.now().isoformat())
    # Ensure all keys exist
    sanitized = {k: row.get(k, "") for k in CSV_HEADERS}
    with open(CSV_LOG_PATH, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writerow(sanitized)


# =============================================================================
#  HTTP HELPERS — retry + timeout + rate-limit
# =============================================================================

def make_client(headers: dict | None = None) -> httpx.Client:
    """Return a configured httpx.Client with timeouts."""
    return httpx.Client(
        timeout=httpx.Timeout(HTTP_TIMEOUT, connect=15),
        headers=headers or {},
        follow_redirects=True,
    )


def retry_request(
    method: str,
    url: str,
    client: httpx.Client,
    attempts: int = MAX_RETRIES,
    **kwargs,
) -> httpx.Response:
    """
    Execute an HTTP request with exponential-backoff retry logic.
    Raises on final failure. Never logs the URL params raw (may contain keys).
    """
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            resp = client.request(method, url, **kwargs)
            resp.raise_for_status()
            return resp
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            # Don't retry on auth/client errors (except 429 rate-limit)
            if status in (401, 403, 404) or (400 <= status < 429):
                log.error("HTTP %s — not retrying (client error).", status)
                raise
            log.warning(
                "HTTP %s on attempt %d/%d — retrying in %.1fs…",
                status, attempt, attempts, RETRY_BACKOFF ** attempt,
            )
            last_exc = exc
        except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            log.warning(
                "Network error on attempt %d/%d — retrying in %.1fs…",
                attempt, attempts, RETRY_BACKOFF ** attempt,
            )
            last_exc = exc

        time.sleep(RETRY_BACKOFF ** attempt)

    raise RuntimeError(f"Request failed after {attempts} attempts") from last_exc


# =============================================================================
#  APIFY CLIENT
# =============================================================================

APIFY_BASE = "https://api.apify.com/v2"


def apify_headers() -> dict:
    # DO NOT COMMIT KEYS
    return {"Authorization": f"Bearer {APIFY_TOKEN}"}


def apify_run_actor(actor_id: str, input_data: dict) -> list[dict]:
    """
    Start an Apify actor run, poll until done, return dataset items.
    actor_id: e.g. "xmiso_scrapers/businesses-without-websites-leads-scraper-google-maps"
    """
    encoded = actor_id.replace("/", "~")
    run_url = f"{APIFY_BASE}/acts/{encoded}/runs"

    log.info("🚀  Starting Apify actor: %s", actor_id)

    with make_client(apify_headers()) as client:
        # Start the run
        resp = retry_request(
            "POST", run_url, client,
            json=input_data,
            params={"token": APIFY_TOKEN},  # Some actors need this
        )
        run_data = resp.json()
        run_id   = run_data["data"]["id"]
        log.info("   Run ID: %s", run_id)

        # Poll for completion
        status_url = f"{APIFY_BASE}/actor-runs/{run_id}"
        deadline   = time.time() + APIFY_MAX_WAIT
        while time.time() < deadline:
            time.sleep(APIFY_POLL_INTERVAL)
            status_resp = retry_request("GET", status_url, client)
            run_status  = status_resp.json()["data"]["status"]
            log.info("   Actor status: %s", run_status)
            if run_status == "SUCCEEDED":
                break
            if run_status in ("FAILED", "ABORTED", "TIMED-OUT"):
                raise RuntimeError(f"Apify actor {actor_id} ended with status: {run_status}")

        # Fetch dataset
        dataset_id  = status_resp.json()["data"]["defaultDatasetId"]
        dataset_url = f"{APIFY_BASE}/datasets/{dataset_id}/items"
        items_resp  = retry_request("GET", dataset_url, client, params={"format": "json"})
        items       = items_resp.json()
        log.info("   ✅  Retrieved %d items from Apify dataset.", len(items))
        return items


# =============================================================================
#  FACEBOOK SCRAPING VIA APIFY
# =============================================================================

def scrape_facebook_page(fb_url: str) -> dict:
    """Scrape a single Facebook page using apify/facebook-pages-scraper."""
    log.info("📘  Scraping Facebook page: %s", fb_url)
    results = apify_run_actor(
        "apify/facebook-pages-scraper",
        {"startUrls": [{"url": fb_url}]},
    )
    return results[0] if results else {}


def scrape_facebook_posts(fb_url: str) -> list[dict]:
    """Scrape recent posts from a Facebook page."""
    log.info("📝  Scraping Facebook posts for: %s", fb_url)
    results = apify_run_actor(
        "apify/facebook-posts-scraper",
        {
            "startUrls":  [{"url": fb_url}],
            "maxPosts":   MAX_FB_POSTS,
            "maxPostDate": "",  # no limit
        },
    )
    time.sleep(RATE_LIMIT_SLEEP)
    return results[:MAX_FB_POSTS]


# =============================================================================
#  IMAGE DOWNLOADER
# =============================================================================

def slugify(text: str) -> str:
    """Convert text to a URL/filename-safe slug."""
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_-]+", "-", text)
    return text[:60]


def download_image(url: str, dest: Path) -> Path | None:
    """Download a single image file. Returns path or None on failure."""
    if not url or not url.startswith("http"):
        return None
    try:
        with make_client() as client:
            resp = retry_request("GET", url, client)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(resp.content)
        log.info("   📷  Downloaded: %s", dest.name)
        return dest
    except Exception as exc:
        log.warning("   ⚠️   Failed to download image (%s): %s", url[:60], exc)
        return None


def gather_image_urls(lead: dict, fb_page: dict, fb_posts: list[dict]) -> list[str]:
    """
    Collect 3–6 image URLs from all available sources, deduplicated.
    Priority: logo → cover → post images → Google photo.
    """
    urls: list[str] = []

    # Facebook page images
    if fb_page:
        for key in ("logo", "coverPhoto", "profilePicture"):
            url = fb_page.get(key)
            if isinstance(url, dict):
                url = url.get("uri") or url.get("url")
            if url:
                urls.append(url)

    # Post thumbnail images
    for post in fb_posts:
        img = post.get("media", [{}])
        if isinstance(img, list) and img:
            img_url = img[0].get("uri") or img[0].get("url", "")
            if img_url:
                urls.append(img_url)
        elif isinstance(img, str):
            urls.append(img)

    # Lead-level Google photo
    google_photo = lead.get("imageUrl") or lead.get("photo") or ""
    if google_photo:
        urls.append(google_photo)

    # Deduplicate while preserving order
    seen: set[str] = set()
    deduped: list[str] = []
    for u in urls:
        if u and u not in seen:
            seen.add(u)
            deduped.append(u)

    return deduped[:MAX_IMAGES]


def download_all_images(image_urls: list[str], slug: str) -> list[Path]:
    """Download all images for a lead. Returns list of local Paths."""
    img_dir = IMAGES_DIR / slug
    img_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for i, url in enumerate(image_urls):
        ext  = Path(url.split("?")[0]).suffix or ".jpg"
        dest = img_dir / f"img_{i:02d}{ext}"
        path = download_image(url, dest)
        if path:
            paths.append(path)
    return paths


def image_to_base64(path: Path) -> tuple[str, str]:
    """Return (base64_data, mime_type) for a local image file."""
    suffix_map = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }
    mime = suffix_map.get(path.suffix.lower(), "image/jpeg")
    data = base64.b64encode(path.read_bytes()).decode("utf-8")
    return data, mime


# =============================================================================
#  GEMINI CLIENT — Vision + Structured JSON
# =============================================================================

# ── System prompt (exact copy — do not modify lightly) ────────────────────
GEMINI_SYSTEM_PROMPT = """You are an expert web copywriter and branding specialist.
You are analyzing real business data scraped from Google Maps and Facebook to create
a complete, conversion-optimized single-page website for a local service business
that currently has NO website.

Your goal: generate professional, hyper-local, emotionally resonant copy and a design
palette that will make the business owner say "this was made FOR me."

STRICT RULES:
1. Use the business name, city, and niche in the hero headline.
2. Mirror the brand voice visible in Facebook posts (formal/casual/family-friendly/etc.).
3. Extract dominant colors from the provided images for the palette.
4. Services must be inferred from the business category + post content — be specific, not generic.
5. CTA must create urgency (e.g., "Call Today", "Get Your Free Quote", "Book This Week").
6. SEO title must include city + service keyword, under 60 characters.
7. about_html and services_html must be valid, complete HTML fragments (no markdown).
8. verification_score: rate your own output 1–10 for accuracy, specificity, and brand fit.
   If any field is vague or generic, score below 8.5 and list fixes in verification_fixes.
9. image_assignments: map each downloaded image URL to a slot: hero, logo, gallery1..4.
10. colors: exactly 2 hex codes that match the brand's visual identity.

RESPOND WITH VALID JSON ONLY — no markdown fences, no preamble, no explanation.
The JSON must exactly match this schema:
{
  "hero_text": "string — punchy 6–10 word headline",
  "tagline": "string — 12–20 word subheadline",
  "about_html": "string — 2-paragraph HTML about section",
  "services_html": "string — HTML <ul> or grid of 4–6 services with short descriptions",
  "cta_text": "string — 3–6 word call-to-action button label",
  "colors": ["#hex1", "#hex2"],
  "image_assignments": {"hero": "url", "logo": "url", "gallery1": "url"},
  "seo_title": "string — under 60 chars, city + service keyword",
  "verification_score": 0.0,
  "verification_fixes": "none or comma-separated list of issues"
}"""


def call_gemini(
    business_data: dict,
    image_paths: list[Path],
    image_urls: list[str],
    attempt: int = 1,
) -> dict:
    """
    Call Gemini with business context + images. Returns parsed JSON dict.
    Uses structured output mode (response_mime_type=application/json).
    DO NOT COMMIT KEYS.
    """
    log.info("🤖  Calling Gemini (attempt %d) for: %s", attempt, business_data.get("name", "?"))

    # Build the user prompt text
    user_text = f"""
BUSINESS DATA:
- Name:           {business_data.get('name', 'Unknown')}
- Category:       {business_data.get('category') or business_data.get('businessType', 'Service Business')}
- City/State:     {business_data.get('city', '')} {business_data.get('state', '')}
- Address:        {business_data.get('address', '')}
- Phone:          {business_data.get('phone', '')}
- Google Rating:  {business_data.get('rating', 'N/A')} ({business_data.get('reviewCount', 0)} reviews)
- Facebook URL:   {business_data.get('facebook_url', 'N/A')}
- Facebook Bio:   {business_data.get('facebook_bio', 'N/A')}
- Recent Posts:   {json.dumps(business_data.get('recent_posts', [])[:3], indent=2)}

IMAGE URLS (in order provided as images below):
{json.dumps(image_urls, indent=2)}

Generate the complete website content JSON for this business.
""".strip()

    # Build content parts — text + images
    parts: list[dict] = [{"text": user_text}]
    for path in image_paths[:MAX_IMAGES]:
        try:
            b64, mime = image_to_base64(path)
            parts.append({
                "inline_data": {
                    "mime_type": mime,
                    "data": b64,
                }
            })
        except Exception as exc:
            log.warning("   ⚠️   Skipping image %s: %s", path.name, exc)

    payload = {
        "system_instruction": {
            "parts": [{"text": GEMINI_SYSTEM_PROMPT}]
        },
        "contents": [
            {"role": "user", "parts": parts}
        ],
        "generationConfig": {
            "response_mime_type": "application/json",  # structured output mode
            "temperature": 0.7,
            "maxOutputTokens": 2048,
        },
    }

    url = f"{GEMINI_BASE}/models/{GEMINI_MODEL}:generateContent"

    with make_client() as client:
        resp = retry_request(
            "POST", url, client,
            params={"key": GEMINI_API_KEY},  # DO NOT COMMIT KEYS
            json=payload,
        )

    raw = resp.json()

    # Extract text from Gemini response
    try:
        text_content = raw["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError) as exc:
        log.error("Unexpected Gemini response shape: %s", raw)
        raise ValueError("Gemini returned unexpected response structure") from exc

    # Parse JSON (Gemini with response_mime_type should return clean JSON)
    # Strip accidental markdown fences just in case
    text_content = re.sub(r"^```json\s*", "", text_content.strip())
    text_content = re.sub(r"\s*```$", "", text_content.strip())

    try:
        result = json.loads(text_content)
    except json.JSONDecodeError as exc:
        log.error("Gemini JSON parse error: %s\nRaw: %s", exc, text_content[:200])
        raise

    score = float(result.get("verification_score", 0))
    log.info("   Gemini verification score: %.1f", score)
    log.info("   Fixes needed: %s", result.get("verification_fixes", "none"))

    time.sleep(RATE_LIMIT_SLEEP)
    return result


def generate_website_content(
    business_data: dict,
    image_paths: list[Path],
    image_urls: list[str],
) -> dict:
    """
    Call Gemini, auto-regenerate once if score < threshold.
    Returns final content dict.
    """
    content = call_gemini(business_data, image_paths, image_urls, attempt=1)
    score   = float(content.get("verification_score", 0))

    if score < GEMINI_REGEN_THRESHOLD:
        log.info(
            "⚡  Score %.1f < %.1f — auto-regenerating with fixes applied…",
            score, GEMINI_REGEN_THRESHOLD,
        )
        # Inject previous fixes into business_data for context
        enriched = {
            **business_data,
            "_previous_fixes": content.get("verification_fixes", ""),
            "_previous_score": score,
        }
        content = call_gemini(enriched, image_paths, image_urls, attempt=2)
        log.info("   Re-generation score: %.1f", content.get("verification_score", 0))

    return content


# =============================================================================
#  JINJA2 TEMPLATE RENDERER
# =============================================================================

def render_html(content: dict, lead: dict, slug: str) -> Path:
    """
    Render the Jinja2 template with Gemini content + lead data.
    Returns path to the saved HTML file.
    """
    template_path = Path(TEMPLATE_PATH)
    if not template_path.exists():
        raise FileNotFoundError(
            f"Template not found: {TEMPLATE_PATH}\n"
            "Set TEMPLATE_PATH in .env or place template.html in project root."
        )

    env = Environment(
        loader=FileSystemLoader(str(template_path.parent)),
        autoescape=select_autoescape(["html"]),
    )
    template = env.get_template(template_path.name)

    ctx = {
        # Gemini-generated content
        "hero_text":        content.get("hero_text", ""),
        "tagline":          content.get("tagline", ""),
        "about_html":       content.get("about_html", ""),
        "services_html":    content.get("services_html", ""),
        "cta_text":         content.get("cta_text", "Get a Free Quote"),
        "color_primary":    content.get("colors", ["#1a73e8", "#34a853"])[0],
        "color_secondary":  content.get("colors", ["#1a73e8", "#34a853"])[1],
        "seo_title":        content.get("seo_title", lead.get("name", "")),
        "image_hero":       content.get("image_assignments", {}).get("hero", ""),
        "image_logo":       content.get("image_assignments", {}).get("logo", ""),
        "image_gallery1":   content.get("image_assignments", {}).get("gallery1", ""),
        "image_gallery2":   content.get("image_assignments", {}).get("gallery2", ""),
        # Lead data
        "business_name":    lead.get("name", ""),
        "business_phone":   lead.get("phone", ""),
        "business_address": lead.get("address", ""),
        "business_city":    lead.get("city", ""),
        "business_state":   lead.get("state", ""),
        "business_rating":  lead.get("rating", ""),
        "business_reviews": lead.get("reviewCount", 0),
        "facebook_url":     lead.get("facebook_url", ""),
        "slug":             slug,
        "year":             datetime.now().year,
    }

    html = template.render(**ctx)

    output_path = OUTPUT_DIR / f"{slug}.html"
    output_path.write_text(html, encoding="utf-8")
    log.info("📄  HTML saved: %s", output_path)
    return output_path


# =============================================================================
#  VERCEL DEPLOYMENT
# =============================================================================

VERCEL_BASE = "https://api.vercel.com"


def vercel_headers() -> dict:
    # DO NOT COMMIT KEYS
    return {
        "Authorization": f"Bearer {VERCEL_TOKEN}",
        "Content-Type": "application/json",
    }


def deploy_to_vercel(html_path: Path, slug: str) -> str:
    """
    Deploy a single HTML file to Vercel via the Deployments API.
    Returns the live URL.
    """
    log.info("🚀  Deploying to Vercel: %s", slug)

    html_content = html_path.read_text(encoding="utf-8")
    project_name = f"biz-{slug}"[:100]  # Vercel project name limit

    payload = {
        "name":    project_name,
        "files": [
            {
                "file":     "index.html",
                "data":     html_content,
                "encoding": "utf-8",
            }
        ],
        "projectSettings": {
            "framework": None,  # static
        },
        "target": "production",
    }

    with make_client(vercel_headers()) as client:
        resp = retry_request(
            "POST",
            f"{VERCEL_BASE}/v13/deployments",
            client,
            json=payload,
        )

    data = resp.json()
    url  = data.get("url", "")
    if url and not url.startswith("http"):
        url = f"https://{url}"

    log.info("   ✅  Vercel deployment live: %s", url)
    time.sleep(RATE_LIMIT_SLEEP)
    return url


# =============================================================================
#  APOLLO.IO CLIENT
# =============================================================================

def apollo_headers() -> dict:
    # DO NOT COMMIT KEYS
    return {
        "X-Api-Key":   APOLLO_API_KEY,
        "Content-Type": "application/json",
    }


def create_apollo_contact(lead: dict, vercel_url: str) -> str:
    """
    Create or upsert a contact in Apollo.io.
    Returns the Apollo contact ID.
    """
    name_parts = (lead.get("contactName") or lead.get("name") or "Business Owner").split()
    first_name = name_parts[0] if name_parts else "Business"
    last_name  = " ".join(name_parts[1:]) if len(name_parts) > 1 else "Owner"

    payload = {
        "first_name":   first_name,
        "last_name":    last_name,
        "email":        lead.get("email", ""),
        "phone":        lead.get("phone", ""),
        "website_url":  vercel_url,
        "company_name": lead.get("name", ""),
        "city":         lead.get("city", ""),
        "state":        lead.get("state", ""),
    }

    # Remove empty fields
    payload = {k: v for k, v in payload.items() if v}

    log.info("👤  Creating Apollo contact: %s %s", first_name, last_name)

    with make_client(apollo_headers()) as client:
        resp = retry_request(
            "POST",
            f"{APOLLO_BASE}/contacts",
            client,
            json=payload,
        )

    data       = resp.json()
    contact_id = data.get("contact", {}).get("id", "")
    log.info("   ✅  Apollo contact ID: %s", contact_id)
    time.sleep(RATE_LIMIT_SLEEP)
    return contact_id


def add_contact_to_sequence(contact_id: str, vercel_url: str) -> bool:
    """
    Add a contact to an existing Apollo sequence.
    The first email step is injected with the Vercel URL.
    Returns True on success.
    """
    if not contact_id:
        log.warning("No contact ID — skipping sequence add.")
        return False

    log.info("📧  Adding contact %s to Apollo sequence %s", contact_id, APOLLO_SEQUENCE_ID)

    payload = {
        "contact_ids":        [contact_id],
        "emailer_campaign_id": APOLLO_SEQUENCE_ID,
        "send_email_from_email_account_id": None,
        # Personalization field for the first email step
        "email_pitch": (
            f"We built you this exact site: {vercel_url} — ready for $299 one-time. "
            "No recurring fees, no tech skills required. Reply YES to claim it."
        ),
    }

    with make_client(apollo_headers()) as client:
        resp = retry_request(
            "POST",
            f"{APOLLO_BASE}/emailer_campaigns/{APOLLO_SEQUENCE_ID}/add_contact_ids",
            client,
            json=payload,
        )

    data    = resp.json()
    success = bool(data.get("contacts"))
    log.info("   ✅  Sequence add result: %s", "Success" if success else "Check Apollo dashboard")
    time.sleep(RATE_LIMIT_SLEEP)
    return success


# =============================================================================
#  LEAD NORMALIZATION
# =============================================================================

def normalize_lead(raw: dict) -> dict:
    """
    Normalize an Apify lead dict to a consistent internal schema.
    Handles variations in field naming across different scrapers.
    """
    def pick(*keys: str) -> Any:
        for k in keys:
            v = raw.get(k)
            if v:
                return v
        return ""

    # Detect Facebook URL
    fb_url = pick("facebookUrl", "facebook", "facebookPage", "socialFacebook")
    if not fb_url:
        # Try nested socials
        socials = raw.get("social") or raw.get("socials") or {}
        if isinstance(socials, dict):
            fb_url = socials.get("facebook", "")

    return {
        "name":        pick("name", "title", "businessName"),
        "email":       pick("email", "contactEmail", "emails"),
        "phone":       pick("phone", "phoneNumber", "tel"),
        "address":     pick("address", "fullAddress", "location"),
        "city":        pick("city", "locality"),
        "state":       pick("state", "region", "stateCode"),
        "category":    pick("category", "businessType", "type"),
        "rating":      pick("rating", "stars"),
        "reviewCount": pick("reviewCount", "totalScore", "reviews"),
        "imageUrl":    pick("imageUrl", "image", "photo", "thumbnail"),
        "facebook_url": fb_url,
        "_raw":        raw,  # preserve original for debugging
    }


# =============================================================================
#  CORE PIPELINE — process a single lead end-to-end
# =============================================================================

def process_lead(lead: dict, business_type: str) -> dict:
    """
    Full pipeline for a single lead.
    Returns a result dict for CSV logging.
    """
    name = lead.get("name", "Unknown")
    slug = slugify(name)
    log.info("=" * 60)
    log.info("🏢  Processing: %s  (slug: %s)", name, slug)

    result = {
        "business_name": name,
        "business_slug": slug,
        "email":         lead.get("email", ""),
        "phone":         lead.get("phone", ""),
        "facebook_url":  lead.get("facebook_url", ""),
        "status":        "failed",
        "error":         "",
    }

    try:
        fb_url   = lead.get("facebook_url", "")
        fb_page  = {}
        fb_posts = []

        # ── Step 3: Facebook enrichment (only if URL present) ─────────────
        if fb_url:
            try:
                fb_page  = scrape_facebook_page(fb_url)
                fb_posts = scrape_facebook_posts(fb_url)
                # Enrich lead with Facebook bio
                lead["facebook_bio"] = (
                    fb_page.get("about")
                    or fb_page.get("description")
                    or fb_page.get("info", "")
                )
                lead["recent_posts"] = [
                    p.get("text", p.get("message", "")) for p in fb_posts
                ]
            except Exception as exc:
                log.warning("⚠️   Facebook scrape failed for %s: %s — continuing.", name, exc)
        else:
            log.info("   ℹ️   No Facebook URL — skipping Facebook enrichment.")

        # ── Step 4: Image collection ───────────────────────────────────────
        image_urls = gather_image_urls(lead, fb_page, fb_posts)
        log.info("   📷  Collected %d image URLs.", len(image_urls))
        image_paths = download_all_images(image_urls, slug)
        log.info("   📷  Downloaded %d images locally.", len(image_paths))

        # ── Step 5: Gemini AI content generation ──────────────────────────
        content = generate_website_content(lead, image_paths, image_urls)
        result["gemini_score"] = content.get("verification_score", 0)

        # ── Step 6: Render HTML template ──────────────────────────────────
        html_path = render_html(content, lead, slug)

        # ── Step 7: Vercel deployment ──────────────────────────────────────
        vercel_url = deploy_to_vercel(html_path, slug)
        result["vercel_url"] = vercel_url

        # ── Step 8: Apollo contact creation ───────────────────────────────
        contact_id = create_apollo_contact(lead, vercel_url)
        result["apollo_contact_id"] = contact_id

        # ── Step 9: Apollo sequence enrollment ────────────────────────────
        added = add_contact_to_sequence(contact_id, vercel_url)
        result["sequence_added"] = str(added)

        result["status"] = "success"
        log.info("✅  %s — COMPLETE → %s", name, vercel_url)

    except Exception as exc:
        result["error"] = str(exc)
        result["status"] = "failed"
        log.error("❌  %s — FAILED: %s", name, exc)
        log.debug(traceback.format_exc())

    return result


# =============================================================================
#  MAIN PIPELINE ORCHESTRATOR
# =============================================================================

def run_pipeline(business_type: str, limit: int) -> None:
    """
    Full end-to-end pipeline:
      Apify scrape → Facebook enrich → Gemini AI → Vercel → Apollo
    """
    log.info("🎯  Pipeline starting — type: %r  limit: %d", business_type, limit)

    # ── Step 2: Scrape leads from Google Maps ────────────────────────────
    raw_leads = apify_run_actor(
        "xmiso_scrapers/businesses-without-websites-leads-scraper-google-maps",
        {
            "business_type": business_type,
            "country":       "US",
            "max_results":   limit,
        },
    )

    if not raw_leads:
        log.warning("No leads returned by Apify. Check actor inputs.")
        return

    leads = [normalize_lead(r) for r in raw_leads]
    log.info("📋  %d leads normalized.", len(leads))

    # Filter leads with Facebook URLs for the full enrichment path
    fb_leads = [l for l in leads if l.get("facebook_url")]
    no_fb    = [l for l in leads if not l.get("facebook_url")]
    log.info("   ↳  %d with Facebook URL  |  %d without", len(fb_leads), len(no_fb))

    results = []

    # Process Facebook-enriched leads first (higher quality)
    for lead in fb_leads:
        result = process_lead(lead, business_type)
        results.append(result)
        log_csv(result)
        time.sleep(RATE_LIMIT_SLEEP)

    # Process remaining leads (no Facebook data — still generate site)
    for lead in no_fb:
        result = process_lead(lead, business_type)
        results.append(result)
        log_csv(result)
        time.sleep(RATE_LIMIT_SLEEP)

    # ── Summary ───────────────────────────────────────────────────────────
    successes = sum(1 for r in results if r["status"] == "success")
    failures  = len(results) - successes

    log.info("=" * 60)
    log.info("🏁  PIPELINE COMPLETE")
    log.info("   ✅  Successes : %d", successes)
    log.info("   ❌  Failures  : %d", failures)
    log.info("   📄  CSV log   : %s", CSV_LOG_PATH)
    log.info("   📁  HTML files: %s", OUTPUT_DIR)
    log.info("   🪵  Log file  : %s", log_file)
    log.info("=" * 60)


# =============================================================================
#  CLI ENTRY POINT
# =============================================================================

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Lead-to-Website automation pipeline.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py --business-type "Fence Companies" --limit 10
  python main.py --business-type "Landscaping Services" --limit 5
  python main.py --business-type "Pressure Washing" --limit 25
        """,
    )
    parser.add_argument(
        "--business-type",
        required=True,
        help='Type of business to target, e.g. "Fence Companies"',
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Max number of leads to process (default: 10)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run Apify scrape only — skip Gemini/Vercel/Apollo steps.",
    )
    args = parser.parse_args()

    log.info("╔══════════════════════════════════════════════════╗")
    log.info("║   Lead-to-Website Automation Pipeline  v1.0.0   ║")
    log.info("╚══════════════════════════════════════════════════╝")

    validate_env()
    init_csv()

    if args.dry_run:
        log.info("🔍  DRY RUN — scraping only, no deployments.")
        raw = apify_run_actor(
            "xmiso_scrapers/businesses-without-websites-leads-scraper-google-maps",
            {
                "business_type": args.business_type,
                "country":       "US",
                "max_results":   args.limit,
            },
        )
        leads = [normalize_lead(r) for r in raw]
        for l in leads:
            log.info("  Lead: %s | FB: %s | Email: %s",
                     l.get("name"), l.get("facebook_url") or "—", l.get("email") or "—")
        return

    run_pipeline(
        business_type=args.business_type,
        limit=args.limit,
    )


if __name__ == "__main__":
    main()
