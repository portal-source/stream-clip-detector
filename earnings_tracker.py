"""
earnings_tracker.py — View earnings across all posted clips.

Usage:
    python earnings_tracker.py            # show summary
    python earnings_tracker.py --update   # update view counts interactively
    python earnings_tracker.py --month    # show this month only
"""

import json
import sys
import argparse
from pathlib import Path
from datetime import datetime, date

sys.path.insert(0, str(Path(__file__).parent))
from config import CONFIG

try:
    from rich.console import Console
    from rich.table import Table
    from rich import box
    HAS_RICH = True
except ImportError:
    HAS_RICH = False

CLIPS_BASE = Path(CONFIG.get("output_dir", "./clips"))
POSTED_DIR = CLIPS_BASE / "posted"

console = Console() if HAS_RICH else None


def load_posted_clips(month_only=False) -> list[dict]:
    if not POSTED_DIR.exists():
        return []

    clips = []
    this_month = date.today().strftime("%Y-%m")

    for d in sorted(POSTED_DIR.iterdir()):
        if not d.is_dir():
            continue
        try:
            with open(d / "post_data.json") as f:
                data = json.load(f)
        except Exception:
            continue

        if month_only:
            created = data.get("created_at", "")
            if not created.startswith(this_month):
                continue

        data["_dir"] = str(d)
        clips.append(data)

    return sorted(clips, key=lambda x: x.get("created_at", ""), reverse=True)


def save_post_data(clip_dir: str, data: dict):
    path = Path(clip_dir) / "post_data.json"
    tmp = {k: v for k, v in data.items() if k != "_dir"}
    with open(path, "w") as f:
        json.dump(tmp, f, indent=2)


def _platform_views(data: dict) -> dict:
    """Read per-platform views from new nested or legacy schema."""
    status = data.get("post_status") or {}
    result = {}
    for plat in ("tiktok", "instagram", "youtube"):
        entry = status.get(plat, {})
        if isinstance(entry, dict):
            result[plat] = entry.get("views", 0)
        else:
            result[plat] = (data.get("view_counts") or {}).get(plat, 0)
    return result

def _get_rate(data: dict) -> float:
    """Read campaign rate from new or legacy schema."""
    return (((data.get("campaign_submission") or {}).get("rate_per_1k"))
            or data.get("rate_per_1k", 0.0) or 0.0)

def _get_campaign_name(data: dict) -> str:
    return ((data.get("campaign_submission") or {}).get("campaign_name")
            or data.get("campaign_name") or "")

def _get_platform_status(data: dict, platform: str) -> str:
    entry = (data.get("post_status") or {}).get(platform, "pending")
    return entry if isinstance(entry, str) else (entry or {}).get("status", "pending")

def _calc_earnings(data: dict) -> float:
    # New schema: earnings.estimated_total takes precedence if views already set
    saved = (data.get("earnings") or {}).get("estimated_total")
    if saved is not None:
        return saved
    rate  = _get_rate(data)
    views = sum(_platform_views(data).values())
    return round((views / 1000) * rate, 4) if views > 0 else 0.0


def show_summary(clips: list[dict]):
    total_views    = sum(sum(_platform_views(c).values()) for c in clips)
    total_earnings = sum(_calc_earnings(c) for c in clips)

    if not HAS_RICH:
        print(f"\n{'CLIP':<35} {'VIEWS':>8}  {'EARNINGS':>10}  {'TK':>6} {'IG':>6} {'YT':>6}")
        print("─" * 75)
        for c in clips:
            name    = c.get("slug", "?")[:34]
            views_d = _platform_views(c)
            views   = sum(views_d.values())
            earned  = _calc_earnings(c)
            print(f"{name:<35} {views:>8,}  ${earned:>9.2f}"
                  f"  {views_d.get('tiktok',0):>6,}"
                  f" {views_d.get('instagram',0):>6,}"
                  f" {views_d.get('youtube',0):>6,}")
        print("─" * 75)
        print(f"{'TOTAL':<35} {total_views:>8,}  ${total_earnings:>9.2f}")
        return

    table = Table(box=box.SIMPLE_HEAD, show_footer=True, padding=(0, 1))
    table.add_column("Clip / Streamer", min_width=28, footer="TOTAL")
    table.add_column("Campaign",        min_width=18)
    table.add_column("Sub?",   justify="center", width=5)
    table.add_column("TikTok",    justify="right", width=9, footer="")
    table.add_column("Instagram", justify="right", width=9)
    table.add_column("YouTube",   justify="right", width=9)
    table.add_column("Total Views", justify="right", width=12,
                     footer=f"[bold]{total_views:,}[/bold]")
    table.add_column("Earnings",   justify="right", width=10,
                     footer=f"[bold green]${total_earnings:.2f}[/bold green]")

    for c in clips:
        views_d = _platform_views(c)
        tk_v    = views_d.get("tiktok", 0)
        ig_v    = views_d.get("instagram", 0)
        yt_v    = views_d.get("youtube", 0)
        total   = tk_v + ig_v + yt_v
        earned  = _calc_earnings(c)
        sub     = c.get("campaign_submission") or {}
        submitted = "[green]✓[/green]" if sub.get("submitted") else "[dim]-[/dim]"

        created = c.get("created_at", "")[:16].replace("T", " ")
        specs   = c.get("video_specs") or {}
        tier    = specs.get("hype_tier", 2)
        tier_s  = f"T{tier}"
        label   = (f"[bold]{c.get('streamer','?').upper()}[/bold]  "
                   f"[dim]{tier_s}[/dim]\n[dim]{created}[/dim]")

        table.add_row(
            label,
            _get_campaign_name(c) or "[dim]-[/dim]",
            submitted,
            f"{tk_v:,}" if tk_v else "[dim]-[/dim]",
            f"{ig_v:,}" if ig_v else "[dim]-[/dim]",
            f"{yt_v:,}" if yt_v else "[dim]-[/dim]",
            f"[bold]{total:,}[/bold]" if total else "[dim]0[/dim]",
            f"[green]${earned:.2f}[/green]" if earned else "[dim]$0.00[/dim]",
        )

    console.print()
    console.print(table)
    console.print(
        f"\n[bold]{len(clips)} clips posted[/bold]  |  "
        f"[bold]{total_views:,} total views[/bold]  |  "
        f"[bold green]${total_earnings:.2f} estimated earnings[/bold green]"
    )
    console.print()


def update_views_interactive(clips: list[dict]):
    """Walk through each posted clip and prompt for updated view counts."""
    print("\nUpdating view counts. Press Enter to skip a field.\n")
    for c in clips:
        sub   = c.get("campaign_submission") or {}
        rate  = _get_rate(c)
        print(f"\n{c.get('streamer','?').upper()} — {c.get('created_at','')[:10]}")
        print(f"  Campaign: {_get_campaign_name(c) or 'None'}  |  ${rate}/1K")
        status  = c.get("post_status") or {}
        changed = False

        for platform in ("tiktok", "instagram", "youtube"):
            if _get_platform_status(c, platform) != "posted":
                continue
            entry   = status.get(platform, {})
            current = (entry.get("views", 0) if isinstance(entry, dict)
                       else (c.get("view_counts") or {}).get(platform, 0))
            raw = input(f"  {platform.capitalize()} views (current: {current:,}): ").strip()
            if raw:
                try:
                    new_views = int(raw.replace(",", ""))
                    # Write to new nested schema
                    if isinstance(entry, dict):
                        entry["views"] = new_views
                        status[platform] = entry
                    else:
                        vc = c.setdefault("view_counts", {})
                        vc[platform] = new_views
                    changed = True
                except ValueError:
                    print(f"  Invalid — keeping {current:,}")

        if changed:
            c["post_status"] = status
            total_v = sum(_platform_views(c).values())
            est     = round((total_v / 1000) * rate, 4)
            earnings = c.setdefault("earnings", {})
            earnings["estimated_total"] = est
            c["earnings"] = earnings
            clip_dir = c.pop("_dir", None)
            if clip_dir:
                save_post_data(clip_dir, c)
                c["_dir"] = clip_dir
            print(f"  Saved. Est. earnings: ${est:.2f}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Earnings tracker")
    parser.add_argument("--update", action="store_true", help="Update view counts interactively")
    parser.add_argument("--month",  action="store_true", help="Show current month only")
    args = parser.parse_args()

    clips = load_posted_clips(month_only=args.month)

    if not clips:
        period = "this month" if args.month else "overall"
        print(f"No posted clips found {period}.")
        print(f"  Posted clips live in: {POSTED_DIR}")
        sys.exit(0)

    if args.update:
        update_views_interactive(clips)
    else:
        show_summary(clips)
