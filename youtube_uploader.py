"""
youtube_uploader.py — Handles OAuth and uploading reels to YouTube.

First-time setup:
1. Go to https://console.cloud.google.com
2. Create a project → Enable "YouTube Data API v3"
3. Create OAuth 2.0 credentials (Desktop App) → Download JSON
4. Save it as client_secrets.json in this folder
5. Run: python youtube_uploader.py --test

YouTube limits (2026):
  - API quota:    10,000 units/day | upload = 1,600 units → ~6 uploads/day
  - Channel cap:  15/day (unverified) / 100+/day (verified)
  - Reset:        midnight Pacific (~08:00 UTC next day)
  - Spacing:      ≥30 min between uploads recommended for watch-time distribution

Flow:
  upload_to_youtube() is called after every reel is built.
  If the daily limit is hit or the gap hasn't elapsed, the clip is added to
  upload_queue.json and NOT discarded. A background worker (start_queue_worker)
  drains the queue whenever a slot opens up.
"""

import os
import time
import pickle
import json
import datetime
import threading
from pathlib import Path

try:
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload
    GOOGLE_AVAILABLE = True
except ImportError:
    GOOGLE_AVAILABLE = False

try:
    import requests as _requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

from config import CONFIG

SCOPES     = ["https://www.googleapis.com/auth/youtube.upload"]
TOKEN_FILE = "youtube_token.pickle"
LOG_FILE   = "upload_log.json"    # daily counter + last-upload timestamp
QUEUE_FILE = "upload_queue.json"  # pending clips that couldn't upload yet


# ─── Daily rate-limit log ─────────────────────────────────────────────────────

def _load_log() -> dict:
    today = datetime.date.today().isoformat()
    try:
        with open(LOG_FILE) as f:
            log = json.load(f)
        if log.get("date") != today:
            log = {"date": today, "count": 0, "last_upload": 0.0}
    except (FileNotFoundError, json.JSONDecodeError):
        log = {"date": today, "count": 0, "last_upload": 0.0}
    return log


def _save_log(log: dict):
    with open(LOG_FILE, "w") as f:
        json.dump(log, f, indent=2)


def _can_upload_now(force_now: bool = False) -> tuple[bool, str]:
    """Returns (ok, reason). ok=True means a slot is available right now.

    force_now=True (a manual upload from the dashboard) bypasses the posting-window
    and gap-timer gates — the user asked for it explicitly — but the hard daily
    quota limit is always enforced so we never blow the YouTube API quota."""

    # ── Posting window check (skipped for manual/forced uploads) ──────────────
    window_start = CONFIG.get("youtube_post_window_start")  # e.g. "22:00"
    window_end   = CONFIG.get("youtube_post_window_end")    # e.g. "23:59"
    if window_start and not force_now:
        now_t  = datetime.datetime.now().time()
        start_t = datetime.time(*map(int, window_start.split(":")))
        end_t   = datetime.time(*map(int, window_end.split(":"))) if window_end else datetime.time(23, 59)
        in_window = start_t <= now_t <= end_t

        if not in_window:
            # Work out when the window next opens
            today = datetime.date.today()
            next_open = datetime.datetime.combine(
                today if now_t < start_t else today + datetime.timedelta(days=1),
                start_t
            )
            mins_until = int((next_open - datetime.datetime.now()).total_seconds() / 60)
            hrs, mins  = divmod(mins_until, 60)
            when = f"today at {window_start}" if now_t < start_t else f"tomorrow at {window_start}"
            return False, f"outside posting window — opens {when} ({hrs}h {mins}m)"

    # ── Daily limit check ─────────────────────────────────────────────────────
    log = _load_log()
    daily_limit = CONFIG.get("youtube_daily_limit", 6)
    gap_seconds = CONFIG.get("youtube_min_gap_minutes", 30) * 60

    if log["count"] >= daily_limit:
        reset_time = datetime.datetime.combine(
            datetime.date.today() + datetime.timedelta(days=1),
            datetime.time(8, 0)
        )
        return False, f"daily limit {log['count']}/{daily_limit} — resets {reset_time.strftime('%H:%M UTC')}"

    # ── Gap timer check (skipped for manual/forced uploads) ───────────────────
    elapsed = time.time() - log["last_upload"]
    if not force_now and log["last_upload"] > 0 and elapsed < gap_seconds:
        wait_min = int((gap_seconds - elapsed) / 60) + 1
        return False, f"gap timer — {wait_min} min until next slot"

    return True, ""


def _record_upload():
    log = _load_log()
    log["count"] += 1
    log["last_upload"] = time.time()
    _save_log(log)


def upload_status() -> str:
    log = _load_log()
    limit    = CONFIG.get("youtube_daily_limit", 6)
    gap_min  = CONFIG.get("youtube_min_gap_minutes", 30)
    elapsed  = int((time.time() - log["last_upload"]) / 60) if log["last_upload"] else 999
    next_min = max(0, gap_min - elapsed)
    queued   = len(_load_queue())
    return f"{log['count']}/{limit} uploads today | next slot in {next_min}min | {queued} queued"


# ─── Persistent upload queue ──────────────────────────────────────────────────

def _load_queue() -> list:
    try:
        with open(QUEUE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _save_queue(q: list):
    with open(QUEUE_FILE, "w") as f:
        json.dump(q, f, indent=2)


def _enqueue(video_path: str, title: str, description: str, game_tag: str = None):
    q = _load_queue()
    if any(item["path"] == video_path for item in q):
        return
    q.append({
        "path": video_path, "title": title, "description": description,
        "game_tag": game_tag,
        "queued_at": datetime.datetime.now().isoformat(),
    })
    _save_queue(q)
    print(f"[YouTube] Queued for later: {Path(video_path).name}  ({len(q)} in queue)")


# ─── Core upload ─────────────────────────────────────────────────────────────

def _get_credentials(creds_file: str = None, token_file: str = None):
    """Load/refresh OAuth credentials. Optionally override the secrets and token paths
    for multi-channel routing (OSRS channel, gambling channel, etc.)."""
    creds_file = creds_file or CONFIG["youtube_credentials_file"]
    token_file = token_file or TOKEN_FILE

    secrets_path = Path(creds_file)
    token_path   = Path(token_file)

    if not secrets_path.exists():
        raise FileNotFoundError(
            f"[YouTube] Credentials file not found: '{secrets_path}'.\n"
            "  Run:  python youtube_uploader.py --test"
        )

    creds = None
    if token_path.exists():
        with open(token_path, "rb") as f:
            creds = pickle.load(f)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            print(f"[YouTube] Refreshing token ({token_file})...")
            creds.refresh(Request())
        else:
            print(f"[YouTube] Opening browser for authorisation ({creds_file})...")
            flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, "wb") as f:
            pickle.dump(creds, f)
        print(f"[YouTube] Token saved: {token_file}")

    return creds


def _credentials_for_game(game_tag: str | None):
    """Return (creds_file, token_file) for the appropriate YouTube channel."""
    if game_tag == "osrs":
        alt = CONFIG.get("youtube_osrs_credentials_file")
    elif game_tag == "gambling":
        alt = CONFIG.get("youtube_gambling_credentials_file")
    else:
        alt = None

    if alt and Path(alt).exists():
        token = f"youtube_token_{game_tag}.pickle"
        return alt, token
    # Fall back to the main channel
    return CONFIG["youtube_credentials_file"], TOKEN_FILE


def _notify_discord(url: str, title: str):
    """Post an upload notification to Discord webhook if configured."""
    webhook = CONFIG.get("discord_webhook_url")
    if not webhook or not HAS_REQUESTS:
        return
    try:
        _requests.post(
            webhook,
            json={"content": f"**New clip uploaded!**\n{title}\n{url}"},
            timeout=10
        )
    except Exception as e:
        print(f"[Discord] Notification failed: {e}")


def _post_upload_actions(video_path: str, title: str, url: str):
    """Discord notification + optional reel file cleanup after a successful upload."""
    _notify_discord(url, title)
    if CONFIG.get("cleanup_reel_after_upload", True):
        try:
            os.remove(video_path)
            print(f"[YouTube] Deleted reel: {Path(video_path).name}")
        except Exception:
            pass


def _do_upload(video_path: str, title: str, description: str,
               game_tag: str = None, thumb_path: str = None) -> str | None:
    """
    Attempt the actual upload. Returns YouTube URL on success, sentinel string on
    permanent failure (MISSING/TOO_SMALL), or None on transient API error (retry).
    Does NOT check rate limits — caller must do that first.
    """
    min_kb  = CONFIG.get("youtube_min_reel_size_kb", 200)

    if not Path(video_path).exists():
        print(f"[YouTube] File missing, skipping: {video_path}")
        return "MISSING"

    size_kb = Path(video_path).stat().st_size // 1024
    if size_kb < min_kb:
        print(f"[YouTube] Skipping — reel too small ({size_kb}KB < {min_kb}KB): {Path(video_path).name}")
        return "TOO_SMALL"

    print(f"\n[YouTube] Uploading: {title}")
    print(f"[YouTube] File: {Path(video_path).name}  ({size_kb}KB) | {upload_status()}")

    try:
        creds_file, token_file = _credentials_for_game(game_tag)
        creds   = _get_credentials(creds_file, token_file)
        youtube = build("youtube", "v3", credentials=creds)

        body = {
            "snippet": {
                "title":       title[:100],
                "description": description,
                "tags":        CONFIG.get("youtube_tags", []),
                "categoryId":  CONFIG.get("youtube_category_id", "20"),
            },
            "status": {
                "privacyStatus":           CONFIG.get("youtube_privacy", "public"),
                "madeForKids":             CONFIG.get("youtube_made_for_kids", False),
                "selfDeclaredMadeForKids": CONFIG.get("youtube_made_for_kids", False),
            }
        }

        media   = MediaFileUpload(video_path, mimetype="video/mp4", resumable=True,
                                  chunksize=1024 * 1024 * 8)
        request = youtube.videos().insert(part=",".join(body.keys()), body=body, media_body=media)

        response = None
        while response is None:
            status, response = request.next_chunk()
            if status:
                print(f"[YouTube] Progress: {int(status.progress() * 100)}%")

        _record_upload()
        video_id = response.get("id", "unknown")
        url = f"https://www.youtube.com/watch?v={video_id}"
        print(f"[YouTube] Uploaded: {url}  |  {upload_status()}")

        # Upload custom thumbnail (best-effort — never fails the whole upload)
        if thumb_path and CONFIG.get("thumbnail_enabled", True) and Path(thumb_path).exists():
            try:
                youtube.thumbnails().set(
                    videoId=video_id,
                    media_body=MediaFileUpload(thumb_path, mimetype="image/jpeg")
                ).execute()
                print(f"[YouTube] Thumbnail set: {Path(thumb_path).name}")
            except Exception as te:
                print(f"[YouTube] Thumbnail upload failed (non-fatal): {te}")
            finally:
                try:
                    os.remove(thumb_path)
                except Exception:
                    pass

        return url

    except Exception as e:
        print(f"[YouTube] Upload failed: {e}")
        return None


# ─── Public API ──────────────────────────────────────────────────────────────

def upload_to_youtube(video_path: str, title: str, description: str,
                      game_tag: str = None, thumb_path: str = None,
                      force_now: bool = False) -> str | None:
    """
    Upload a reel. If rate-limited, adds it to the queue for the background
    worker to retry — the clip is never silently dropped.

    force_now=True (manual dashboard upload) bypasses the posting-window/gap gates.
    """
    if not GOOGLE_AVAILABLE:
        print("[YouTube] google-api-python-client not installed, skipping upload.")
        return None

    ok, reason = _can_upload_now(force_now=force_now)
    if not ok:
        print(f"[YouTube] Rate limited ({reason}) — queueing clip")
        _enqueue(video_path, title, description, game_tag=game_tag)
        return None

    result = _do_upload(video_path, title, description,
                        game_tag=game_tag, thumb_path=thumb_path)
    if result is None:
        # Transient API error — queue for retry
        _enqueue(video_path, title, description, game_tag=game_tag)
    elif result not in ("MISSING", "TOO_SMALL"):
        _post_upload_actions(video_path, title, result)
        return result
    return None


# ─── Background queue worker ──────────────────────────────────────────────────

def _queue_worker():
    """
    Runs in a daemon thread. Every 5 minutes checks whether a rate-limit slot
    has opened up, then drains one item from the queue.
    """
    while True:
        time.sleep(300)   # check every 5 minutes
        q = _load_queue()
        if not q:
            continue

        ok, reason = _can_upload_now()
        if not ok:
            continue

        item = q[0]
        path  = item["path"]
        title = item["title"]
        desc  = item["description"]
        game_tag = item.get("game_tag")   # may be absent in older queue entries

        print(f"\n[YouTube] Queue worker uploading: {Path(path).name}")
        result = _do_upload(path, title, desc, game_tag=game_tag)

        # Remove from queue for any terminal result (success, missing, too small)
        if result is not None:
            q = _load_queue()
            q = [i for i in q if i["path"] != path]
            _save_queue(q)
            print(f"[YouTube] Queue: {len(q)} remaining")

            if result not in ("MISSING", "TOO_SMALL"):
                _post_upload_actions(path, title, result)


def start_queue_worker():
    """Start the background upload queue drainer. Call once at startup."""
    t = threading.Thread(target=_queue_worker, daemon=True, name="yt-queue")
    t.start()
    print(f"[YouTube] Queue worker started | {upload_status()}")


if __name__ == "__main__":
    import sys
    if "--test" in sys.argv:
        print("Testing YouTube authentication...")
        _get_credentials()
        print("Authentication successful.")
        print(f"Upload status: {upload_status()}")
        q = _load_queue()
        print(f"Queued clips: {len(q)}")
        for item in q:
            print(f"  {item['queued_at']}  {Path(item['path']).name}")
