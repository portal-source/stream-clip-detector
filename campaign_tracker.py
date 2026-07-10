"""
campaign_tracker.py — Manages active clipping campaigns.

Campaigns are stored in campaigns.json alongside this file.
Add campaigns after signing up on Whop / ClipAffiliates / Kick.

Priority order (highest payout first):
  Kick program ($30/1K) > Whop/ClipAffiliates high-rate ($10+/1K) > others by rate

Usage:
    python campaign_tracker.py            # list all campaigns
    python campaign_tracker.py --add      # interactive add wizard
    python campaign_tracker.py --toggle n3on-kick-001
    python campaign_tracker.py --remove  n3on-kick-001
"""

import json
import argparse
from pathlib import Path
from datetime import datetime

CAMPAIGNS_FILE = Path(__file__).parent / "campaigns.json"

# ─── Storage ──────────────────────────────────────────────────────────────────

def load_campaigns() -> list:
    try:
        with open(CAMPAIGNS_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_campaigns(campaigns: list):
    with open(CAMPAIGNS_FILE, "w") as f:
        json.dump(campaigns, f, indent=2)


# ─── Queries ──────────────────────────────────────────────────────────────────

def get_active_campaigns() -> list:
    today = datetime.now().date().isoformat()
    result = []
    for c in load_campaigns():
        if not c.get("active", True):
            continue
        expires = c.get("expires")
        if expires and today > expires:
            continue
        result.append(c)
    return result


def campaigns_for_streamer(slug: str) -> list:
    """Return all active campaigns matching this Kick slug, priority-sorted."""
    slug = slug.lower()
    matches = []
    for c in get_active_campaigns():
        kick_channel    = (c.get("kick_channel") or "").lower()
        streamer_slug   = (c.get("streamer_slug") or "").lower()
        if kick_channel == slug or streamer_slug == slug:
            matches.append(c)
    return _priority_sort(matches)


def best_campaign_for_streamer(slug: str) -> dict | None:
    """Return the highest-priority active campaign for a streamer, or None."""
    matches = campaigns_for_streamer(slug)
    return matches[0] if matches else None


def _priority_sort(campaigns: list) -> list:
    """
    Sort: Kick program ($30/1K) → Whop/ClipAffiliates high-rate (≥$10) → all others by rate.
    """
    def _rank(c):
        rate     = c.get("rate_per_1k_views", 0.0) or 0.0
        platform = (c.get("platform") or "").lower()
        if platform == "kick_program":
            return (0, -rate)
        if platform in ("whop", "clipaffiliates") and rate >= 10:
            return (1, -rate)
        return (2, -rate)
    return sorted(campaigns, key=_rank)


# ─── CLI ──────────────────────────────────────────────────────────────────────

def _add_interactive():
    print("\n=== Add Campaign ===")
    campaigns = load_campaigns()

    campaign_id = input("Campaign ID (e.g. n3on-kick-001): ").strip()
    if any(c["id"] == campaign_id for c in campaigns):
        print(f"Campaign '{campaign_id}' already exists.")
        return

    print("\nPlatform options: whop | kick_program | clipaffiliates")
    platform = input("Platform: ").strip().lower()

    print("\nCampaign type: live_kick (monitors Kick stream) | manual (no auto-monitoring)")
    campaign_type_raw = input("Campaign type [live_kick]: ").strip().lower()
    campaign_type = campaign_type_raw if campaign_type_raw in ("live_kick", "manual") else "live_kick"

    creator_name = input("Creator/brand name (e.g. N3on):           ").strip()
    kick_channel = input("Kick channel slug (e.g. n3on):            ").strip().lower()
    name         = input("Campaign name (human-readable):           ").strip()

    rate_str = input("Rate per 1,000 views (USD, e.g. 10.00 or 30.00): ").strip()
    try:
        rate = float(rate_str)
    except ValueError:
        print("Invalid rate — using 0.0")
        rate = 0.0

    raw_tags = input("Required hashtags (comma-separated, e.g. #n3on,#kick): ").strip()
    req_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]

    raw_extra = input("Extra hashtags (comma-separated, or blank): ").strip()
    extra_tags = [t.strip() for t in raw_extra.split(",") if t.strip()]

    print("\nContent category: variety | gaming | osrs | gambling | irl")
    content_cat = input("Content category [gaming]: ").strip().lower() or "gaming"

    cap_req        = input("Caption requirements (or blank):                   ").strip()
    submission_url = input("Campaign submission URL (to get paid, or blank):   ").strip()
    src_url        = input("Campaign source URL (or blank):                    ").strip()
    expires        = input("Expiry date YYYY-MM-DD (or blank):                 ").strip()

    clips_cap_raw = input("Max clips per session [8]:                         ").strip()
    try:
        clips_cap = int(clips_cap_raw) if clips_cap_raw else 8
    except ValueError:
        clips_cap = 8

    notes = input("Notes (or blank):                                  ").strip()

    print("\nPlatforms that track views for this campaign (comma-separated):")
    print("  Options: tiktok, instagram, youtube_shorts")
    raw_tracked = input("Tracked platforms [tiktok,instagram,youtube_shorts]: ").strip()
    if raw_tracked:
        tracked = [t.strip() for t in raw_tracked.split(",") if t.strip()]
    else:
        tracked = ["tiktok", "instagram", "youtube_shorts"]

    now = datetime.now().isoformat()
    c = {
        "id":                      campaign_id,
        "campaign_type":           campaign_type,
        "platform":                platform,
        "creator_name":            creator_name,
        "kick_channel":            kick_channel or None,
        "streamer_slug":           kick_channel or None,   # backwards compat
        "campaign_name":           name,
        "content_category":        content_cat,
        "rate_per_1k_views":       rate,
        "rate_currency":           "USD",
        "required_hashtags":       req_tags,
        "extra_hashtags":          extra_tags,
        "caption_requirements":    cap_req,
        "required_caption_prefix": "",
        "source_url":              src_url,
        "submission_url":          submission_url or None,
        "platforms_tracked":       tracked,
        "max_clips_session":       clips_cap,
        "budget_remaining":        None,
        "expires":                 expires or None,
        "notes":                   notes,
        "active":                  True,
        "added_at":                now,
        "last_modified":           now,
    }
    campaigns.append(c)
    save_campaigns(campaigns)
    print(f"\nAdded: {campaign_id}  (${rate}/1K on {platform}, type={campaign_type})")
    if campaign_type == "live_kick" and kick_channel:
        print(f"  Daemon will monitor kick.com/{kick_channel} when active.")


def _list():
    campaigns = load_campaigns()
    if not campaigns:
        print("No campaigns. Use --add to add one.")
        print("\nSign up at:")
        print("  Whop:              https://whop.com            ($2-20/1K, variable)")
        print("  ClipAffiliates:    https://clipaffiliates.com  (variable, best CPM)")
        print("  Kick program:      https://kick.com            ($30/1K, apply first)")
        return

    print(f"\n{'ID':<28} {'PLATFORM':<14} {'STREAMER':<12} {'RATE/1K':>8}  {'EXPIRES':<12}  ACTIVE")
    print("─" * 84)
    for c in _priority_sort(campaigns):
        active  = "[YES]" if c.get("active") else " no "
        rate    = f"${c.get('rate_per_1k_views', 0):.2f}"
        expires = c.get("expires") or "no limit"
        slug    = c.get("kick_channel") or c.get("streamer_slug") or ""
        print(f"{c['id']:<28} {c['platform']:<14} {slug:<12} {rate:>8}  {expires:<12}  {active}")

    active_n = sum(1 for c in campaigns if c.get("active"))
    print(f"\n{active_n} active / {len(campaigns)} total")


def _toggle(campaign_id: str):
    campaigns = load_campaigns()
    for c in campaigns:
        if c["id"] == campaign_id:
            c["active"] = not c.get("active", True)
            save_campaigns(campaigns)
            status = "ACTIVE" if c["active"] else "inactive"
            print(f"Campaign '{campaign_id}' → {status}")
            return
    print(f"Campaign '{campaign_id}' not found.")


def _remove(campaign_id: str):
    campaigns = load_campaigns()
    before = len(campaigns)
    campaigns = [c for c in campaigns if c["id"] != campaign_id]
    if len(campaigns) < before:
        save_campaigns(campaigns)
        print(f"Removed: {campaign_id}")
    else:
        print(f"Not found: {campaign_id}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Clipping campaign manager")
    parser.add_argument("--add",    action="store_true", help="Add a new campaign interactively")
    parser.add_argument("--toggle", metavar="ID",        help="Toggle active/inactive")
    parser.add_argument("--remove", metavar="ID",        help="Delete a campaign")
    args = parser.parse_args()

    if args.add:
        _add_interactive()
    elif args.toggle:
        _toggle(args.toggle)
    elif args.remove:
        _remove(args.remove)
    else:
        _list()
