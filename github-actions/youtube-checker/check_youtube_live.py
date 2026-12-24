#!/usr/bin/env python3
"""
RZ7 YouTube Live Detection — yt-dlp based checker.

Uses yt-dlp to check each channel's /streams tab for live broadcasts.
This avoids the YouTube Data API v3 quota system entirely.

Approach:
  1. Fetch the channel's /streams tab with flat extraction (lightweight).
     - If the first entry has live_status == "is_live", the channel is LIVE.
     - If all entries are "was_live" or "is_upcoming", the channel is OFFLINE.
  2. For LIVE channels, attempt a deep extraction of the live video to get
     viewer count and thumbnail. If deep extraction fails (bot detection),
     fall back to the flat-extracted title + constructed thumbnail URL.

Key principle: NEVER mark a member OFFLINE just because a request failed.
On failure or unclear results, report UNKNOWN (leave existing status unchanged).

Usage:
  python check_youtube_live.py                        # check all YouTube members
  python check_youtube_live.py --slug bhoomika-valli  # check one member
  python check_youtube_live.py --limit 3              # check first N members
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from http.cookiejar import MozillaCookieJar

import requests
import yt_dlp

# ── Supabase config from environment ────────────────────────────
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
YOUTUBE_COOKIES_FILE = os.environ.get("YOUTUBE_COOKIES_FILE", "")

# ── Constants ───────────────────────────────────────────────────
CHECKED_BY = "ytdlp"
REQUEST_TIMEOUT = 30
INTER_MEMBER_DELAY = 2

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def build_streams_url(channel_url: str) -> str:
    """Build the /streams URL for a YouTube channel handle."""
    url = channel_url.rstrip("/")
    if url.endswith("/streams"):
        return url
    if url.endswith("/live"):
        url = url[:-len("/live")]
    return url + "/streams"


def check_streams_tab(streams_url: str) -> dict:
    """
    Check a channel's /streams tab using flat extraction.

    Returns a dict with:
      status: "LIVE" | "OFFLINE" | "UNKNOWN"
      video_id: str or None
      title: str or None
      error: str or None
    """
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": True,
        "http_headers": BROWSER_HEADERS,
        "socket_timeout": REQUEST_TIMEOUT,
    }

    # Must exist before the try block: the DownloadError handlers below
    # reference it even when extraction fails before assignment.
    subscribers = None

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(streams_url, download=False)

        if info is None:
            return {"status": "UNKNOWN", "video_id": None, "title": None, "subscribers": None, "error": "no info"}

        subscribers = info.get("channel_follower_count")
        if not isinstance(subscribers, int) or subscribers < 0:
            subscribers = None

        entries = info.get("entries") or []

        # Check the first few entries for a live stream
        for entry in entries[:5]:
            if not entry:
                continue
            live_status = entry.get("live_status")
            if live_status == "is_live":
                return {
                    "subscribers": subscribers, 
                    "status": "LIVE",
                    "video_id": entry.get("id"),
                    "title": entry.get("title"),
                    "error": None,
                }

        # No live entry found — channel is offline
        return {"status": "OFFLINE", "video_id": None, "title": None, "subscribers": subscribers, "error": None}

    except yt_dlp.utils.DownloadError as e:
        err_str = str(e)
        # "Unable to recognize tab page" → channel genuinely has no streams tab
        if "Unable to recognize tab page" in err_str:
            return {"status": "OFFLINE", "video_id": None, "title": None, "subscribers": subscribers, "error": None}
        log(f"  DownloadError: {err_str[:200]}")
        return {"status": "UNKNOWN", "video_id": None, "title": None, "subscribers": None, "error": err_str[:500]}

    except Exception as e:
        log(f"  Unexpected error: {type(e).__name__}: {e}")
        return {"status": "UNKNOWN", "video_id": None, "title": None, "subscribers": None, "error": f"{type(e).__name__}: {e}"}


INITIAL_DATA_PATTERN = re.compile(r"(?P<name>ytInitialPlayerResponse|ytInitialData)\s*=", re.ASCII)
EXPLICIT_VIEWER_KEYS = {
    "concurrentViewers",
    "concurrent_viewers",
    "concurrent_view_count",
    "watchingNow",
    "watching_now",
    "viewerCount",
}
VIEWER_TEXT_KEYS = {
    "viewCount",
    "shortViewCount",
    "extraShortViewCount",
    "viewCountText",
    "viewerCount",
    "watchingNow",
    "watching_now",
}
VIEWER_RENDERER_KEYS = {
    "videoViewCountRenderer",
    "liveChatRenderer",
    "liveBroadcastDetails",
}


def _extract_json_object(text: str, start: int) -> dict | None:
    object_start = text.find("{", start)
    if object_start < 0:
        return None

    depth = 0
    in_string = False
    escaped = False
    for index in range(object_start, len(text)):
        character = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue

        if character == '"':
            in_string = True
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                try:
                    payload = json.loads(text[object_start:index + 1])
                except json.JSONDecodeError:
                    return None
                return payload if isinstance(payload, dict) else None

    return None


def _extract_initial_payloads(html_text: str) -> list[dict]:
    payloads = []
    for match in INITIAL_DATA_PATTERN.finditer(html_text):
        payload = _extract_json_object(html_text, match.end())
        if payload is not None:
            payloads.append(payload)
    return payloads


def _parse_exact_count(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if not isinstance(value, str):
        return None

    normalized = value.strip()
    if not re.fullmatch(r"[0-9][0-9,\s]*", normalized):
        return None
    return int(normalized.replace(",", "").replace(" ", ""))


def _parse_watching_text(value: object) -> int | None:
    if not isinstance(value, str) or "watching" not in value.lower():
        return None

    match = re.search(r"(?<![\w.])([0-9][0-9,\s]*)\s+watching(?:\s+now)?\b", value, re.IGNORECASE)
    return _parse_exact_count(match.group(1)) if match else None


def _find_watching_text(value: object) -> int | None:
    if isinstance(value, str):
        return _parse_watching_text(value)
    if isinstance(value, list):
        for item in value:
            count = _find_watching_text(item)
            if count is not None:
                return count
        return None
    if isinstance(value, dict):
        for child in value.values():
            count = _find_watching_text(child)
            if count is not None:
                return count
    return None


def _find_concurrent_viewers(value: object) -> int | None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in EXPLICIT_VIEWER_KEYS:
                count = _parse_exact_count(child)
                if count is not None:
                    return count
            if key in VIEWER_TEXT_KEYS or key in VIEWER_RENDERER_KEYS:
                count = _find_watching_text(child)
                if count is not None:
                    return count
            count = _find_concurrent_viewers(child)
            if count is not None:
                return count
    elif isinstance(value, list):
        for child in value:
            count = _find_concurrent_viewers(child)
            if count is not None:
                return count
    return None


def _find_thumbnail(value: object) -> str | None:
    if isinstance(value, dict):
        thumbnails = value.get("thumbnails")
        if isinstance(thumbnails, list):
            for thumbnail in reversed(thumbnails):
                if isinstance(thumbnail, dict) and isinstance(thumbnail.get("url"), str):
                    return thumbnail["url"]
        for child in value.values():
            thumbnail = _find_thumbnail(child)
            if thumbnail:
                return thumbnail
    elif isinstance(value, list):
        for child in value:
            thumbnail = _find_thumbnail(child)
            if thumbnail:
                return thumbnail
    return None


SUBSCRIBER_TEXT_PATTERN = re.compile(r"([0-9][0-9.,]*)\s*([KkMmBb])?\s*subscribers?", re.IGNORECASE)
SUFFIX_MULTIPLIERS = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}


def _parse_subscriber_text(value: object) -> int | None:
    """Parse the count YouTube itself publishes, e.g. '59K subscribers' → 59000."""
    if not isinstance(value, str):
        return None
    match = SUBSCRIBER_TEXT_PATTERN.search(value)
    if not match:
        return None
    number = float(match.group(1).replace(",", ""))
    suffix = (match.group(2) or "").upper()
    number *= SUFFIX_MULTIPLIERS.get(suffix, 1)
    count = int(number)
    return count if count >= 0 else None


def _find_subscriber_count(value: object) -> int | None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in ("subscriberCountText", "subscriberCount"):
                count = _parse_subscriber_text(child)
                if count is not None:
                    return count
            count = _find_subscriber_count(child)
            if count is not None:
                return count
    elif isinstance(value, list):
        for child in value:
            count = _find_subscriber_count(child)
            if count is not None:
                return count
    return None


def build_about_url(channel_url: str) -> str:
    url = channel_url.rstrip("/")
    for tab in ("/streams", "/live", "/featured", "/videos", "/about"):
        if url.endswith(tab):
            url = url[: -len(tab)]
    return url + "/about"


def fetch_subscriber_count(channel_url: str) -> int | None:
    """
    Read the subscriber count from the channel's public About page.

    Separate from live detection; a failure here never affects LIVE/OFFLINE
    results and simply leaves the previously saved count untouched.
    """
    try:
        response = requests.get(
            build_about_url(channel_url),
            headers={**BROWSER_HEADERS, "Accept": "text/html"},
            timeout=REQUEST_TIMEOUT,
        )
    except Exception:
        log("  Channel about page request failed (non-fatal)")
        return None

    if response.status_code != 200:
        log(f"  Channel about page returned HTTP {response.status_code} (non-fatal)")
        return None

    for payload in _extract_initial_payloads(response.text):
        count = _find_subscriber_count(payload)
        if count is not None:
            log(f"  Channel subscribers: {count}")
            return count

    log("  Channel page contained no subscriber count")
    return None


def _load_youtube_cookies() -> MozillaCookieJar | None:
    if not os.path.isfile(YOUTUBE_COOKIES_FILE):
        return None

    try:
        cookies = MozillaCookieJar(YOUTUBE_COOKIES_FILE)
        cookies.load(ignore_discard=True, ignore_expires=True)
        return cookies
    except Exception:
        log("  Public viewer page cookie file could not be loaded; continuing without it")
        return None


def try_fetch_live_details(video_id: str) -> dict:
    """
    Read a live viewer count from YouTube's public watch-page metadata.

    Only explicit concurrent-viewer fields or exact `watching now` text are accepted.
    Total view counts are never used as a fallback.
    """
    page_urls = [
        f"https://www.youtube.com/watch?v={video_id}",
        f"https://www.youtube.com/live/{video_id}",
    ]
    cookies = _load_youtube_cookies()
    fallback_thumbnail = None

    for page_url in page_urls:
        try:
            response = requests.get(
                page_url,
                headers={**BROWSER_HEADERS, "Accept": "text/html"},
                cookies=cookies,
                timeout=REQUEST_TIMEOUT,
            )
        except Exception:
            log("  Public viewer page request failed (non-fatal)")
            continue

        if response.status_code != 200:
            log(f"  Public viewer page returned HTTP {response.status_code} (non-fatal)")
            continue

        payloads = _extract_initial_payloads(response.text)
        for payload in payloads:
            fallback_thumbnail = fallback_thumbnail or _find_thumbnail(payload)
            viewers = _find_concurrent_viewers(payload)
            if viewers is not None:
                log(f"  Public page concurrent viewers: {viewers}")
                return {"viewers": viewers, "thumbnail": fallback_thumbnail}

        log("  Public page contained no exact concurrent viewer value")

    return {
        "viewers": None,
        "thumbnail": fallback_thumbnail or f"https://i.ytimg.com/vi/{video_id}/maxresdefault_live.jpg",
    }


# ── Supabase API helpers ────────────────────────────────────────

def supabase_select(url: str, key: str, params: dict | None = None) -> list:
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    query = ""
    if params:
        query = "?" + "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in params.items())
    resp = requests.get(f"{url}/rest/v1/players{query}", headers=headers, timeout=15)
    resp.raise_for_status()
    return resp.json()


def supabase_update(url: str, key: str, row_id: str, data: dict) -> None:
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    resp = requests.patch(
        f"{url}/rest/v1/players?id=eq.{row_id}",
        headers=headers,
        json=data,
        timeout=15,
    )
    resp.raise_for_status()


# ── Main checker logic ──────────────────────────────────────────

def run_check(supabase_url: str, supabase_key: str, slug_filter: str | None = None, limit: int | None = None) -> dict:
    params = {"select": "id,slug,name,youtube_url,youtube_is_live,youtube_viewer_count"}
    if slug_filter:
        params["slug"] = f"eq.{slug_filter}"

    log("Fetching YouTube members from Supabase...")
    members = supabase_select(supabase_url, supabase_key, params)
    yt_members = [m for m in members if m.get("youtube_url")]
    if limit:
        yt_members = yt_members[:limit]

    log(f"Found {len(yt_members)} YouTube member(s) to check.")

    results = {"checked": 0, "live": 0, "offline": 0, "unknown": 0, "errors": 0, "members": []}
    now_iso = datetime.now(timezone.utc).isoformat()

    for member in yt_members:
        name = member["name"]
        slug = member["slug"]
        channel_url = member["youtube_url"]
        streams_url = build_streams_url(channel_url)

        log(f"Checking: {name} ({slug})")
        check = check_streams_tab(streams_url)

        results["checked"] += 1
        status = check["status"]
        results[status.lower()] += 1
        if check["error"]:
            results["errors"] += 1

        video_id = check["video_id"]
        title = check["title"]
        # Flat extraction rarely carries the count; fall back to the About page.
        subscribers = check.get("subscribers")
        if subscribers is None:
            subscribers = fetch_subscriber_count(channel_url)
        previous_viewers = member.get("youtube_viewer_count")
        viewers = int(previous_viewers or 0)
        thumbnail = None
        video_url = None

        if status == "LIVE" and video_id:
            video_url = f"https://www.youtube.com/watch?v={video_id}"
            log(f"  → LIVE: {title}")
            # Viewer count comes from a separate public-page fetch, never from yt-dlp
            details = try_fetch_live_details(video_id)
            if details["viewers"] is not None:
                viewers = details["viewers"]
                log(f"  → Viewers: {viewers}")
            else:
                log(f"  → Viewers unavailable; preserving previous count: {viewers}")
            thumbnail = details["thumbnail"]
        elif status == "OFFLINE":
            log(f"  → OFFLINE")
        else:
            log(f"  → UNKNOWN (leaving existing status)")

        member_result = {
            "name": name,
            "slug": slug,
            "channel_url": channel_url,
            "subscribers": subscribers,
            "status": status,
            "title": title,
            "viewers": viewers,
            "video_url": video_url,
        }
        results["members"].append(member_result)

        # ── Update Supabase ──
        if status == "UNKNOWN":
            update_data = {
                "youtube_last_checked": now_iso,
                "youtube_checked_by": CHECKED_BY,
            }
        elif status == "LIVE":
            update_data = {
                "youtube_is_live": True,
                "youtube_live_title": title,
                "youtube_viewer_count": viewers,
                "youtube_video_url": video_url,
                "youtube_thumbnail_url": thumbnail,
                "youtube_last_checked": now_iso,
                "youtube_checked_by": CHECKED_BY,
            }
        else:  # OFFLINE
            update_data = {
                "youtube_is_live": False,
                "youtube_live_title": None,
                "youtube_viewer_count": 0,
                "youtube_video_url": None,
                "youtube_thumbnail_url": None,
                "youtube_last_checked": now_iso,
                "youtube_checked_by": CHECKED_BY,
            }
        if subscribers is not None:
            update_data["youtube_subscribers"] = subscribers
            log(f"  → YouTube subscribers: {subscribers}")

        try:
            supabase_update(supabase_url, supabase_key, member["id"], update_data)
            log(f"  → DB updated ({status})")
        except Exception as e:
            log(f"  → DB update FAILED: {e}")
            member_result["db_error"] = str(e)

        if member != yt_members[-1]:
            time.sleep(INTER_MEMBER_DELAY)

    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="RZ7 YouTube Live Checker (yt-dlp)")
    parser.add_argument("--slug", type=str, default=None, help="Check a single member by slug")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of members to check")
    args = parser.parse_args()

    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        log("ERROR: SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set.")
        return 1

    log("=" * 60)
    log("RZ7 YouTube Live Checker — yt-dlp /streams method")
    log("=" * 60)

    results = run_check(SUPABASE_URL, SUPABASE_SERVICE_KEY, args.slug, args.limit)
    print(json.dumps(results, indent=2))

    has_db_errors = any("db_error" in m for m in results["members"])
    return 1 if has_db_errors else 0


if __name__ == "__main__":
    sys.exit(main())
