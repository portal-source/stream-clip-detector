"""
posting_queue.py — Human posting dashboard.

Run this separately while the clipper is running:
    python posting_queue.py

Workflow:
  1. Script detects hype → builds reel → saves to clips/queue/{slug}/
  2. You open this dashboard
  3. Pick a clip, copy the caption, post on TikTok
  4. Press [t] to mark TikTok done → clip moves to clips/posted/
  5. Repeat — target: under 60 seconds per clip

The dashboard refreshes on each input so new clips appear automatically.
"""

import json
import shutil
import sys
import os
from pathlib import Path
from datetime import datetime

# Rich is required for this dashboard
try:
    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel
    from rich.text import Text
    from rich.columns import Columns
    from rich import box
    HAS_RICH = True
except ImportError:
    HAS_RICH = False

# pyperclip copies caption to clipboard automatically
try:
    import pyperclip
    HAS_PYPERCLIP = True
except ImportError:
    HAS_PYPERCLIP = False

# Add parent to path so we can import config
sys.path.insert(0, str(Path(__file__).parent))
from config import CONFIG

# ─── Paths ────────────────────────────────────────────────────────────────────

CLIPS_BASE   = Path(CONFIG.get("output_dir", "./clips"))
QUEUE_DIR    = CLIPS_BASE / "queue"
POSTED_DIR   = CLIPS_BASE / "posted"
ARCHIVED_DIR = CLIPS_BASE / "archived"

console = Console() if HAS_RICH else None


def ensure_dirs():
    for d in [QUEUE_DIR, POSTED_DIR, ARCHIVED_DIR]:
        d.mkdir(parents=True, exist_ok=True)


# ─── Post data I/O ────────────────────────────────────────────────────────────

def load_post_data(clip_dir: Path) -> dict:
    try:
        with open(clip_dir / "post_data.json") as f:
            return json.load(f)
    except Exception:
        return {}


def save_post_data(clip_dir: Path, data: dict):
    with open(clip_dir / "post_data.json", "w") as f:
        json.dump(data, f, indent=2)


# ─── Queue helpers ────────────────────────────────────────────────────────────

def get_queued_clips() -> list[tuple[Path, dict]]:
    """All clips in /queue/, sorted by hype_score descending."""
    ensure_dirs()
    clips = []
    for d in sorted(QUEUE_DIR.iterdir()):
        if d.is_dir() and (d / "post_data.json").exists():
            data = load_post_data(d)
            if data:
                clips.append((d, data))
    clips.sort(key=lambda x: x[1].get("hype_score", 0), reverse=True)
    return clips


def _total_earnings() -> float:
    total = 0.0
    if POSTED_DIR.exists():
        for d in POSTED_DIR.iterdir():
            if d.is_dir():
                data = load_post_data(d)
                total += data.get("estimated_earnings", 0.0)
    return total


def _mark_platform(clip_dir: Path, data: dict, platform: str):
    """Mark one platform as posted and update earnings estimate."""
    data["post_status"][platform] = "posted"
    data["post_timestamps"][platform] = datetime.now().isoformat()

    # Recalculate estimated earnings from all posted platforms
    rate = data.get("rate_per_1k", 0.0)
    total_views = sum(data.get("view_counts", {}).values())
    data["estimated_earnings"] = round((total_views / 1000) * rate, 4)

    save_post_data(clip_dir, data)


def _move_to_posted(clip_dir: Path):
    dest = POSTED_DIR / clip_dir.name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.move(str(clip_dir), str(dest))
    return dest


def _move_to_archived(clip_dir: Path):
    dest = ARCHIVED_DIR / clip_dir.name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.move(str(clip_dir), str(dest))
    return dest


# ─── Display ─────────────────────────────────────────────────────────────────

def _status_cell(s: str) -> str:
    if s == "posted":  return "[green]DONE[/green]"
    if s == "pending": return "[yellow]PEND[/yellow]"
    return "[dim] -- [/dim]"


def show_queue(clips: list[tuple[Path, dict]]):
    earnings = _total_earnings()
    pending_n = len(clips)

    if not HAS_RICH:
        print(f"\n=== CLIP POSTING QUEUE  |  {pending_n} pending  |  Earned: ${earnings:.2f} ===\n")
        print(f"{'#':<4} {'STREAMER':<14} {'DUR':>5}  {'CAMPAIGN':<24}  {'RATE/1K':>8}  {'HYPE':>5}")
        print("─" * 72)
        for i, (d, data) in enumerate(clips, 1):
            dur      = f"{int(data.get('clip_duration_seconds', 0))}s"
            campaign = data.get("campaign_name", "No campaign")[:23]
            rate     = f"${data.get('rate_per_1k', 0):.2f}" if data.get("rate_per_1k") else "  -"
            hype     = f"{data.get('hype_score', 0):.1f}"
            print(f"{i:<4} {data.get('streamer','?').upper():<14} {dur:>5}  {campaign:<24}  {rate:>8}  {hype:>5}")
        return

    title_str = (
        f"[bold cyan]CLIP POSTING QUEUE[/bold cyan]"
        f"  [dim]|[/dim]  [yellow]{pending_n} pending[/yellow]"
        f"  [dim]|[/dim]  [green]Earned: ${earnings:.2f}[/green]"
    )

    table = Table(
        title=None, show_header=True, header_style="bold",
        box=box.SIMPLE_HEAD, padding=(0, 1)
    )
    table.add_column("#",        style="dim",       width=4)
    table.add_column("Streamer", style="bold white", min_width=12)
    table.add_column("Dur",      justify="right",   width=5)
    table.add_column("Campaign", min_width=22)
    table.add_column("Rate/1K",  justify="right",   width=8)
    table.add_column("Hype",     justify="right",   width=6)
    table.add_column("TikTok",   justify="center",  width=8)
    table.add_column("IG",       justify="center",  width=6)
    table.add_column("YT",       justify="center",  width=6)

    for i, (d, data) in enumerate(clips, 1):
        dur      = f"{int(data.get('clip_duration_seconds', 0))}s"
        campaign = data.get("campaign_name", "[dim]No campaign[/dim]")
        rate     = f"${data.get('rate_per_1k', 0):.2f}" if data.get("rate_per_1k") else "[dim]-[/dim]"
        hype_val = data.get("hype_score", 0)
        hype_col = "green" if hype_val >= 6 else ("yellow" if hype_val >= 4 else "red")
        status   = data.get("post_status", {})
        table.add_row(
            str(i),
            data.get("streamer", "?").upper(),
            dur,
            campaign,
            rate,
            f"[{hype_col}]{hype_val:.1f}[/{hype_col}]",
            _status_cell(status.get("tiktok", "pending")),
            _status_cell(status.get("instagram", "pending")),
            _status_cell(status.get("youtube", "pending")),
        )

    console.print()
    console.print(title_str)
    console.print(table)


def show_clip_detail(clip_dir: Path, data: dict):
    streamer  = data.get("streamer", "?").upper()
    hype      = data.get("hype_score", 0)
    dur       = int(data.get("clip_duration_seconds", 0))
    campaign  = data.get("campaign_name", "No campaign")
    rate      = data.get("rate_per_1k", 0)
    triggers  = " + ".join(data.get("hype_reasons", ["unknown"]))
    viewers   = data.get("viewer_count", 0)
    status    = data.get("post_status", {})

    # Build the full caption text
    caption_body = data.get("tiktok_caption", "")
    hashtags     = " ".join(data.get("hashtags", []))
    req_tags     = " ".join(data.get("required_hashtags", []))
    full_caption = "\n".join(filter(None, [caption_body, hashtags, req_tags]))

    clip_path = clip_dir / "clip.mp4"
    thumb_path = clip_dir / "thumbnail.jpg"

    if HAS_PYPERCLIP and full_caption:
        try:
            pyperclip.copy(full_caption)
            copied_note = " [green](copied to clipboard ✓)[/green]"
        except Exception:
            copied_note = ""
    else:
        copied_note = "" if not HAS_PYPERCLIP else ""

    if HAS_RICH:
        console.print()
        console.print(Panel(
            f"[bold]{streamer}[/bold]  •  Hype [yellow]{hype:.1f}[/yellow]  •  {dur}s  •  [dim]{viewers:,} viewers[/dim]\n"
            f"[dim]Trigger: {triggers}[/dim]",
            title=f"[cyan]{clip_dir.name}[/cyan]",
            border_style="cyan"
        ))

        console.print(f"[bold]Campaign:[/bold] {campaign}  •  [green]${rate:.2f}/1K views[/green]")
        console.print(f"[bold]Clip:[/bold]     {clip_path}")
        if thumb_path.exists():
            console.print(f"[bold]Thumb:[/bold]    {thumb_path}")
        console.print()

        console.print(Panel(
            f"{full_caption}{copied_note}",
            title="[bold yellow]TIKTOK CAPTION — copy & paste this[/bold yellow]",
            border_style="yellow",
        ))

        tk_done = status.get("tiktok")    == "posted"
        ig_done = status.get("instagram") == "posted"
        yt_done = status.get("youtube")   == "posted"

        console.print()
        actions = []
        if not tk_done: actions.append("[bold][t][/bold] TikTok posted")
        if not ig_done: actions.append("[bold][i][/bold] Instagram posted")
        if not yt_done: actions.append("[bold][y][/bold] YouTube queued")
        actions += ["[bold][a][/bold] All done", "[bold][s][/bold] Skip/archive", "[bold][b][/bold] Back"]
        console.print("  " + "   ".join(actions))
        console.print()
    else:
        print(f"\n{'─'*60}")
        print(f"  {streamer}  |  Hype {hype:.1f}  |  {dur}s  |  {viewers:,} viewers")
        print(f"  Trigger: {triggers}")
        print(f"  Campaign: {campaign}  —  ${rate:.2f}/1K views")
        print(f"  Clip: {clip_path}")
        print(f"\n--- CAPTION ---")
        print(full_caption)
        print("───────────────")
        print("\n[t] TikTok  [i] Instagram  [y] YouTube  [a] All  [s] Skip  [b] Back")


# ─── Main loop ────────────────────────────────────────────────────────────────

def run():
    if not HAS_RICH:
        print("TIP: pip install rich  for a better UI")

    while True:
        clips = get_queued_clips()

        if HAS_RICH:
            console.clear()
        else:
            print("\n" + "="*70)

        if not clips:
            msg = "No clips in queue. Script will add them as hype moments are detected."
            if HAS_RICH:
                console.print(f"\n[dim]{msg}[/dim]\n")
            else:
                print(f"\n  {msg}\n")

            cmd = input("  [r] refresh  [q] quit > ").strip().lower()
            if cmd == "q":
                break
            continue

        show_queue(clips)

        if HAS_RICH:
            console.print("  Enter [bold]clip #[/bold] to inspect, [bold]r[/bold] to refresh, [bold]q[/bold] to quit")
            cmd = console.input("  > ").strip().lower()
        else:
            cmd = input("\n  Enter clip # to inspect, r to refresh, q to quit\n  > ").strip().lower()

        if cmd == "q":
            break
        if cmd == "r" or cmd == "":
            continue

        try:
            idx = int(cmd) - 1
            if not (0 <= idx < len(clips)):
                raise ValueError
        except ValueError:
            continue

        clip_dir, data = clips[idx]

        # ── Clip detail loop ─────────────────────────────────────────────────
        while True:
            if HAS_RICH:
                console.clear()
            show_clip_detail(clip_dir, data)

            if HAS_RICH:
                action = console.input("  > ").strip().lower()
            else:
                action = input("  > ").strip().lower()

            if action == "b":
                break

            if action == "s":
                _move_to_archived(clip_dir)
                if HAS_RICH:
                    console.print("[dim]Clip archived.[/dim]")
                else:
                    print("Clip archived.")
                break

            platforms_done = []
            if action == "t":
                platforms_done = ["tiktok"]
            elif action == "i":
                platforms_done = ["instagram"]
            elif action == "y":
                platforms_done = ["youtube"]
            elif action == "a":
                platforms_done = ["tiktok", "instagram", "youtube"]

            if platforms_done:
                for p in platforms_done:
                    _mark_platform(clip_dir, data, p)

                any_posted = any(
                    v == "posted" for v in data.get("post_status", {}).values()
                )
                if any_posted and clip_dir.parent == QUEUE_DIR:
                    clip_dir = _move_to_posted(clip_dir)
                    data = load_post_data(clip_dir)

                done_str = " + ".join(p.upper() for p in platforms_done)
                if HAS_RICH:
                    console.print(f"[green]✓ Marked {done_str} as posted[/green]")
                else:
                    print(f"✓ Marked {done_str} as posted")

                all_posted = all(
                    data["post_status"].get(p) == "posted"
                    for p in ["tiktok", "instagram", "youtube"]
                )
                if all_posted:
                    if HAS_RICH:
                        console.print("[bold green]All platforms done! Moving on.[/bold green]")
                    else:
                        print("All platforms done!")
                    break

                # Reload and redisplay updated state
                data = load_post_data(clip_dir)


if __name__ == "__main__":
    run()
