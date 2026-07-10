"""
check_live.py — Quick standalone check of which watchlist streamers are live on Kick.

Run:  python check_live.py

Reads the active channels from campaigns.json and prints who's live + viewers.
No AI, no daemon — just a one-off Kick API check.
"""

import sys
import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import requests
except ImportError:
    print("requests not installed. Run:  pip install requests")
    sys.exit(1)

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept": "application/json",
}


def load_active_channels():
    p = Path(__file__).parent / "campaigns.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"Could not read campaigns.json: {e}")
        return []
    out = []
    for c in data:
        if c.get("active"):
            ch = c.get("kick_channel") or c.get("streamer_slug")
            if ch:
                out.append((ch, str(c.get("content_category", "")).lower()))
    return out


def check(item):
    ch, cat = item
    try:
        r = requests.get(f"https://kick.com/api/v2/channels/{ch}", headers=HEADERS, timeout=10)
        if r.status_code == 403:
            return (ch, cat, "rate-limited (403)", 0, "")
        if r.status_code != 200:
            return (ch, cat, f"HTTP {r.status_code}", 0, "")
        ls = r.json().get("livestream")
        if ls:
            title = (ls.get("session_title", "") or "").encode("ascii", "replace").decode()
            return (ch, cat, "LIVE", ls.get("viewer_count", 0), title[:50])
        return (ch, cat, "offline", 0, "")
    except Exception as e:
        return (ch, cat, f"error: {str(e)[:25]}", 0, "")


def main():
    channels = load_active_channels()
    if not channels:
        print("No active channels in campaigns.json.")
        return

    print(f"Checking {len(channels)} watchlist channels...\n")
    results = []
    with ThreadPoolExecutor(max_workers=min(len(channels), 8)) as ex:
        for f in as_completed([ex.submit(check, c) for c in channels]):
            results.append(f.result())

    # Live first (by viewers), then offline/other
    results.sort(key=lambda x: (x[2] != "LIVE", -x[3]))

    live = [r for r in results if r[2] == "LIVE"]
    print(f"=== {len(live)} LIVE / {len(channels)} watched ===\n")
    for ch, cat, status, viewers, title in results:
        niche = "OSRS" if cat == "osrs" else cat or "?"
        if status == "LIVE":
            print(f"  🔴 {ch:<16} {viewers:>7,}  [{niche}]  {title}")
        else:
            print(f"     {ch:<16} {status:<18} [{niche}]")


if __name__ == "__main__":
    main()
