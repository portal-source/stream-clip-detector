"""
dashboard.py — Broadcast control room for human clip posting.

    python dashboard.py

Layout:
  LEFT   (25%): Today's posting schedule with slot timers
  CENTRE (45%): Priority-sorted clip queue
  RIGHT  (30%): Earnings summary

Alert bar activates 15 min before each scheduled post slot.

Keys:
  ↑ / ↓   Navigate queue
  P        Preview clip in OS media player (tiktok_cut.mp4)
  A        Assign selected clip to next open TikTok slot
  1-9      Assign to specific slot number
  C        Copy TikTok caption to clipboard
  F        Open clip folder in file explorer
  S        Skip / archive selected clip
  U        Update view counts interactively
  Q        Quit

In detail view (press Enter or clip number to open):
  T        Mark TikTok as posted
  I        Mark Instagram as posted
  Y        Mark YouTube as posted
  A        Mark all platforms as posted
  O        Open campaign submission URL in browser
  M        Mark campaign as submitted (after submitting on platform)
  C        Copy caption
  F        Open folder
  P        Preview
  S        Skip/archive
  B / Esc  Back to queue

Alert bar:
  D        Dismiss campaign check reminder for 24 hours
"""

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from config import CONFIG

# ─── Optional dependencies ────────────────────────────────────────────────────

try:
    from rich.console import Console
    from rich.layout import Layout
    from rich.live import Live
    from rich.table import Table
    from rich.panel import Panel
    from rich.text import Text
    from rich.columns import Columns
    from rich import box
    HAS_RICH = True
except ImportError:
    print("Install rich:  pip install rich")
    sys.exit(1)

try:
    import readchar
    HAS_READCHAR = True
except ImportError:
    HAS_READCHAR = False
    print("TIP: pip install readchar  for keyboard navigation")

try:
    import pyperclip
    HAS_PYPERCLIP = True
except ImportError:
    HAS_PYPERCLIP = False

try:
    from plyer import notification as _plyer
    HAS_PLYER = True
except ImportError:
    HAS_PLYER = False

# ─── Paths & constants ────────────────────────────────────────────────────────

CLIPS_BASE    = Path(CONFIG.get("output_dir", "./clips"))
QUEUE_DIR     = CLIPS_BASE / "queue"
POSTED_DIR    = CLIPS_BASE / "posted"
ARCHIVED_DIR  = CLIPS_BASE / "archived"
SCHEDULE_FILE = CLIPS_BASE / "schedule.json"
STATUS_FILE   = Path("status") / "daemon_status.json"

TIKTOK_SLOTS  = CONFIG.get("dashboard_tiktok_slots",    ["10:00", "14:00", "19:00"])
IG_SLOTS      = CONFIG.get("dashboard_instagram_slots", ["09:00", "15:00"])
IG_UNLOCK     = CONFIG.get("dashboard_instagram_unlock_date", None)  # "YYYY-MM-DD"
YT_AUTO_TIME  = CONFIG.get("dashboard_youtube_auto_time", "05:00")

ALERT_WARN_MINS   = 15    # warn this many minutes before post time
MAX_CAMPAIGN_RATE = 30.0  # Kick program rate — used to normalise campaign score 0-1
NEW_CLIP_NOTIFY_SCORE = 75.0  # priority score threshold for desktop notification

console = Console()

# ─── Schedule management ─────────────────────────────────────────────────────

def _empty_slot(t: str, locked: bool = False) -> dict:
    return {"time": t, "slug": None, "status": "locked" if locked else "empty"}

def _ig_locked() -> bool:
    if IG_UNLOCK is None:
        return True
    try:
        return date.today() < date.fromisoformat(IG_UNLOCK)
    except ValueError:
        return True

def load_schedule() -> dict:
    today = date.today().isoformat()
    try:
        with open(SCHEDULE_FILE) as f:
            sched = json.load(f)
        if sched.get("date") == today:
            return sched
    except Exception:
        pass
    # New day — fresh schedule
    locked = _ig_locked()
    return {
        "date": today,
        "tiktok":    [_empty_slot(t) for t in TIKTOK_SLOTS],
        "instagram": [_empty_slot(t, locked=locked) for t in IG_SLOTS],
    }

def save_schedule(sched: dict):
    CLIPS_BASE.mkdir(parents=True, exist_ok=True)
    with open(SCHEDULE_FILE, "w") as f:
        json.dump(sched, f, indent=2)

def _next_empty_slot(sched: dict, platform: str = "tiktok") -> int | None:
    """Return index of first empty slot for the platform, or None."""
    for i, slot in enumerate(sched.get(platform, [])):
        if slot["status"] == "empty":
            return i
    return None

def assign_to_slot(sched: dict, platform: str, slot_idx: int, slug: str) -> bool:
    slots = sched.get(platform, [])
    if 0 <= slot_idx < len(slots) and slots[slot_idx]["status"] in ("empty",):
        slots[slot_idx]["slug"] = slug
        slots[slot_idx]["status"] = "pending"
        save_schedule(sched)
        return True
    return False

def unassign_slot(sched: dict, platform: str, slot_idx: int):
    slots = sched.get(platform, [])
    if 0 <= slot_idx < len(slots):
        slots[slot_idx]["slug"] = None
        slots[slot_idx]["status"] = "empty"
        save_schedule(sched)

def mark_slot_posted(sched: dict, platform: str, slug: str):
    for slot in sched.get(platform, []):
        if slot.get("slug") == slug:
            slot["status"] = "posted"
            save_schedule(sched)
            return

# ─── Alert detection ─────────────────────────────────────────────────────────

def _parse_hhmm(t: str) -> int:
    """Return minutes since midnight."""
    h, m = t.split(":")
    return int(h) * 60 + int(m)

def _detect_alert(sched: dict, clips_by_slug: dict) -> dict:
    """
    Returns an alert dict:
      type: "idle" | "soon" | "now" | "missed" | "new_clip"
      platform, slot, slug, clip_data, minutes_until
    """
    now_mins = datetime.now().hour * 60 + datetime.now().minute

    for platform in ("tiktok", "instagram"):
        for slot in sched.get(platform, []):
            if slot["status"] not in ("pending",):
                continue
            slug = slot.get("slug")
            if not slug:
                continue
            slot_mins = _parse_hhmm(slot["time"])
            diff = slot_mins - now_mins  # positive = future, negative = past

            clip_data = clips_by_slug.get(slug, {})
            ctx = {"platform": platform, "slot": slot["time"], "slug": slug,
                   "clip_data": clip_data, "minutes_until": diff}

            if -30 <= diff < -2:
                return {"type": "missed", **ctx}
            if -2 <= diff <= 2:
                return {"type": "now", **ctx}
            if 0 < diff <= ALERT_WARN_MINS:
                return {"type": "soon", **ctx}

    return {"type": "idle", "platform": None, "slot": None, "slug": None,
            "clip_data": {}, "minutes_until": None}

def _next_slot_str(sched: dict) -> str:
    now_mins = datetime.now().hour * 60 + datetime.now().minute
    candidates = []
    for platform in ("tiktok", "instagram"):
        for slot in sched.get(platform, []):
            if slot["status"] in ("empty", "pending"):
                sm = _parse_hhmm(slot["time"])
                if sm > now_mins:
                    candidates.append((sm - now_mins, platform.upper(), slot["time"]))
    if not candidates:
        return "No more slots today"
    candidates.sort()
    mins, plat, t = candidates[0]
    h, m = divmod(mins, 60)
    wait = f"{h}h {m}m" if h else f"{m}m"
    return f"{plat} {t} in {wait}"

# ─── Clip data loading ───────────────────────────────────────────────────────

def _get_hype_score(data: dict) -> float:
    """Read hype_score from new or legacy schema."""
    return (data.get("video_specs") or {}).get("hype_score") or data.get("hype_score", 0)

def _get_rate(data: dict) -> float:
    """Read campaign rate from new or legacy schema."""
    return ((data.get("campaign_submission") or {}).get("rate_per_1k")
            or data.get("rate_per_1k", 0.0) or 0.0)

def _get_tier(data: dict) -> int:
    """Read hype tier from new schema; default 2."""
    return (data.get("video_specs") or {}).get("hype_tier", 2)

def _get_tiktok_dur(data: dict) -> int:
    """Read TikTok cut duration from new or legacy schema."""
    specs = data.get("video_specs") or {}
    return int(specs.get("tiktok_duration_seconds")
               or data.get("clip_duration_seconds", 0))

def _get_submission(data: dict) -> dict:
    """Return campaign_submission sub-object or empty dict."""
    return data.get("campaign_submission") or {}

def _get_post_status_str(data: dict, platform: str) -> str:
    """Return post status string for a platform, handling both old and new schema."""
    st = (data.get("post_status") or {}).get(platform, "pending")
    return st if isinstance(st, str) else (st or {}).get("status", "pending")

def _priority_score(data: dict) -> float:
    hype       = min(_get_hype_score(data) * 10.0, 100.0)
    rate       = _get_rate(data)
    campaign   = min(rate / MAX_CAMPAIGN_RATE, 1.0) * 100.0
    age_h      = _age_hours(data.get("created_at", ""))
    recency    = max(0.0, 1.0 - max(0.0, age_h - 2.0) * 0.1) * 100.0
    return round(hype * 0.4 + campaign * 0.4 + recency * 0.2, 1)

def _age_hours(created_at: str) -> float:
    try:
        return (datetime.now() - datetime.fromisoformat(created_at)).total_seconds() / 3600
    except Exception:
        return 0.0

def _age_str(created_at: str) -> str:
    try:
        delta = datetime.now() - datetime.fromisoformat(created_at)
        mins = int(delta.total_seconds() / 60)
        if mins < 60:
            return f"{mins}m ago"
        h, m = divmod(mins, 60)
        return f"{h}h {m}m ago" if m else f"{h}h ago"
    except Exception:
        return "?"

def load_queue_clips() -> list[tuple[Path, dict]]:
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    clips = []
    for d in sorted(QUEUE_DIR.iterdir()):
        if d.is_dir() and (d / "post_data.json").exists():
            try:
                with open(d / "post_data.json") as f:
                    data = json.load(f)
                data["_priority"] = _priority_score(data)
                clips.append((d, data))
            except Exception:
                pass
    clips.sort(key=lambda x: x[1]["_priority"], reverse=True)
    return clips

def load_posted_clips() -> list[dict]:
    if not POSTED_DIR.exists():
        return []
    clips = []
    for d in POSTED_DIR.iterdir():
        if d.is_dir() and (d / "post_data.json").exists():
            try:
                with open(d / "post_data.json") as f:
                    clips.append(json.load(f))
            except Exception:
                pass
    return clips

def _total_earned(posted: list[dict]) -> float:
    total = 0.0
    for c in posted:
        # New schema: earnings.estimated_total; old: estimated_earnings
        earned = (c.get("earnings") or {}).get("estimated_total")
        if earned is None:
            earned = c.get("estimated_earnings", 0.0)
        total += earned or 0.0
    return total

def save_post_data(clip_dir: Path, data: dict):
    tmp = {k: v for k, v in data.items() if not k.startswith("_")}
    with open(clip_dir / "post_data.json", "w") as f:
        json.dump(tmp, f, indent=2)

# ─── System notifications ────────────────────────────────────────────────────

_notified: set[str] = set()  # dedup

def _notify(title: str, message: str, tag: str = "", urgent: bool = False):
    key = f"{tag or title}:{message[:30]}"
    if key in _notified:
        return
    _notified.add(key)
    if not HAS_PLYER:
        return
    try:
        _plyer.notify(title=title, message=message,
                      app_name="Kick Clipper", timeout=0 if urgent else 8)
    except Exception:
        pass

# ─── Clip actions ─────────────────────────────────────────────────────────────

def _preview_clip(clip_dir: Path):
    # Try tiktok_cut.mp4 first (new schema), fall back to clip.mp4 (old)
    for name in ("tiktok_cut.mp4", "clip.mp4"):
        p = clip_dir / name
        if p.exists():
            try:
                if sys.platform == "win32":
                    os.startfile(str(p))
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(p)])
                else:
                    subprocess.Popen(["xdg-open", str(p)])
            except Exception:
                pass
            return

def _open_folder(clip_dir: Path):
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", str(clip_dir)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(clip_dir)])
        else:
            subprocess.Popen(["xdg-open", str(clip_dir)])
    except Exception:
        pass

def _get_caption_field(data: dict, field: str) -> str:
    """Read from new captions sub-object or fall back to top-level keys."""
    caps = data.get("captions") or {}
    return caps.get(field) or data.get(field, "")

def _copy_caption(data: dict) -> bool:
    if not HAS_PYPERCLIP:
        return False
    full = _build_full_caption(data)
    try:
        pyperclip.copy(full)
        return True
    except Exception:
        return False

def _build_full_caption(data: dict) -> str:
    caps = data.get("captions") or {}
    body = caps.get("tiktok") or data.get("tiktok_caption", "")
    tags = " ".join(caps.get("hashtags") or data.get("hashtags", []))
    req  = " ".join(caps.get("required_hashtags") or data.get("required_hashtags", []))
    return "\n".join(p for p in [body, tags, req] if p)

def _mark_platform(clip_dir: Path, data: dict, platform: str,
                    post_url: str | None = None) -> dict:
    """Mark a platform as posted, updating nested or legacy post_status schema."""
    status = data.setdefault("post_status", {})
    now_iso = datetime.now().isoformat()
    entry = status.get(platform, "pending")
    if isinstance(entry, dict):
        entry["status"]    = "posted"
        entry["posted_at"] = now_iso
        if post_url:
            entry["post_url"] = post_url
        status[platform] = entry
    else:
        # Legacy flat schema — migrate to nested
        status[platform] = {
            "status":    "posted",
            "posted_at": now_iso,
            "post_url":  post_url,
            "views":     0,
        }

    # Update earnings using new or legacy schema
    rate = _get_rate(data)
    earnings = data.setdefault("earnings", {})
    per_plat  = earnings.setdefault("per_platform", {})
    views_all = sum(
        (status.get(p, {}).get("views") if isinstance(status.get(p), dict)
         else data.get("view_counts", {}).get(p, 0))
        for p in ["tiktok", "instagram", "youtube"]
    )
    total_est = round((views_all / 1000) * rate, 4)
    earnings["estimated_total"] = total_est
    data["earnings"] = earnings

    save_post_data(clip_dir, data)
    return data


def _mark_campaign_submitted(clip_dir: Path, data: dict) -> dict:
    """Mark campaign_submission.submitted = True in post_data.json."""
    sub = data.setdefault("campaign_submission", {})
    sub["submitted"]    = True
    sub["submitted_at"] = datetime.now().isoformat()
    data["campaign_submission"] = sub
    save_post_data(clip_dir, data)
    return data


def _open_submission_url(data: dict) -> bool:
    """Open campaign submission URL in default browser. Returns True if URL found."""
    sub = _get_submission(data)
    url = sub.get("submission_url") or data.get("submission_url")
    if not url:
        return False
    try:
        import webbrowser
        webbrowser.open(url)
        return True
    except Exception:
        return False

def _move_to_posted(clip_dir: Path) -> Path:
    dest = POSTED_DIR / clip_dir.name
    POSTED_DIR.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.move(str(clip_dir), str(dest))
    return dest

def _move_to_archived(clip_dir: Path) -> Path:
    dest = ARCHIVED_DIR / clip_dir.name
    ARCHIVED_DIR.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.move(str(clip_dir), str(dest))
    return dest

# ─── Rendering ───────────────────────────────────────────────────────────────

def _stars(score: float, max_score: float = 100.0) -> str:
    n = max(1, min(5, round(score / max_score * 5)))
    return "[yellow]★[/yellow]" * n + "[dim]☆[/dim]" * (5 - n)

def _campaign_label(data: dict) -> str:
    sub  = _get_submission(data)
    rate = sub.get("rate_per_1k") or _get_rate(data)
    name = sub.get("campaign_name") or data.get("campaign_name") or ""
    plat = (sub.get("platform") or data.get("campaign_platform") or "").lower()
    if plat == "kick_program" or rate >= 20:
        return f"[bold green]★ {name or 'KICK PROGRAM'} ${rate:.0f}/1K[/bold green]"
    if rate >= 5:
        return f"[green]{name or plat.upper() or 'CAMPAIGN'} ${rate:.0f}/1K[/green]"
    if rate > 0:
        return f"[yellow]{name or plat.upper() or 'CAMPAIGN'} ${rate:.2f}/1K[/yellow]"
    return "[dim]No campaign — organic[/dim]"

def render_header(sched: dict) -> Panel:
    now  = datetime.now().strftime("%a %d %b  %H:%M:%S")
    nxt  = _next_slot_str(sched)
    text = Text()
    text.append("🎬 KICK CLIPPER", style="bold cyan")
    text.append(f"  |  {now}", style="dim")
    text.append(f"  |  ⏱ Next: {nxt}", style="yellow")
    return Panel(text, box=box.HORIZONTALS, padding=(0, 1))

def render_schedule(sched: dict, clips_by_slug: dict) -> Panel:
    today_posted = sum(
        1 for slot in sched.get("tiktok", []) if slot["status"] == "posted"
    )

    lines = Text()
    lines.append("TIKTOK\n", style="bold cyan")

    now_mins = datetime.now().hour * 60 + datetime.now().minute

    for i, slot in enumerate(sched.get("tiktok", []), 1):
        slot_mins = _parse_hhmm(slot["time"])
        diff      = slot_mins - now_mins
        st        = slot["status"]
        slug      = slot.get("slug")

        if st == "posted":
            dot = "[green]●[/green]"
        elif st == "pending" and diff <= 0:
            dot = "[red]●[/red]"
        elif st == "pending" and diff <= ALERT_WARN_MINS:
            dot = "[yellow]◉[/yellow]"
        elif st == "pending":
            dot = "[yellow]○[/yellow]"
        else:
            dot = "[dim]○[/dim]"

        clip_name = ""
        if slug and slug in clips_by_slug:
            clip_name = clips_by_slug[slug].get("streamer", "")[:10].upper()
        elif st == "empty":
            clip_name = "[dim](empty)[/dim]"

        time_style = "bold white" if (st == "pending" and diff <= ALERT_WARN_MINS and diff >= -2) else "default"
        lines.append(f" {dot} {slot['time']} ", style=time_style)
        if clip_name:
            lines.append(clip_name)
        lines.append("\n")

    # Instagram section
    locked    = _ig_locked()
    lines.append("\nINSTAGRAM REELS\n", style="bold cyan")
    if locked:
        days_left = ""
        if IG_UNLOCK:
            try:
                delta = date.fromisoformat(IG_UNLOCK) - date.today()
                days_left = f" ({delta.days}d)"
            except Exception:
                pass
        lines.append(f" [dim]⚫ Unlocks Week 3{days_left}[/dim]\n")
        lines.append(f" [dim]Set dashboard_instagram_unlock_date[/dim]\n")
        lines.append(f" [dim]in config.py to activate[/dim]\n")
    else:
        for i, slot in enumerate(sched.get("instagram", []), 1):
            st   = slot["status"]
            slug = slot.get("slug")
            dot  = "[green]●[/green]" if st == "posted" else "[yellow]○[/yellow]" if st == "pending" else "[dim]○[/dim]"
            clip_name = clips_by_slug[slug].get("streamer", "")[:10].upper() if slug and slug in clips_by_slug else "[dim](empty)[/dim]"
            lines.append(f" {dot} {slot['time']} {clip_name}\n")

    # YouTube auto line
    lines.append(f"\nYOUTUBE SHORTS\n", style="bold cyan")
    lines.append(f" [cyan]⚡ AUTO at {YT_AUTO_TIME}[/cyan]\n")
    lines.append(f" [dim]Handled by pipeline[/dim]\n")

    lines.append(f"\n[dim]Posted today: {today_posted}/{len(TIKTOK_SLOTS)}[/dim]")

    return Panel(lines, title="[bold]TODAY'S SCHEDULE[/bold]",
                 border_style="cyan", padding=(0, 1))

def _tier_badge(tier: int) -> str:
    if tier == 1: return "[bold red]T1[/bold red]"
    if tier == 2: return "[yellow]T2[/yellow]"
    return "[dim]T3[/dim]"

def render_queue(clips: list[tuple[Path, dict]], selected: int,
                 message: str = "") -> Panel:
    if not clips:
        t = Text("\n  No clips in queue.\n  The clipper will add them automatically.", style="dim")
        return Panel(t, title="[bold]CLIP QUEUE[/bold]", border_style="cyan")

    table = Table(box=None, show_header=True, header_style="bold dim",
                  padding=(0, 1), expand=True)
    table.add_column("#",        width=3)
    table.add_column("Tier",     width=4, justify="center")
    table.add_column("Rating",   width=7)
    table.add_column("Streamer", min_width=9)
    table.add_column("Dur",      width=5, justify="right")
    table.add_column("Campaign", min_width=18)
    table.add_column("Age",      width=8)
    table.add_column("TK",       width=4, justify="center")
    table.add_column("IG",       width=4, justify="center")
    table.add_column("Sub",      width=4, justify="center")

    now = datetime.now()
    for i, (d, data) in enumerate(clips):
        is_sel = i == selected
        prefix = "[bold cyan]▶[/bold cyan] " if is_sel else "  "
        num    = f"{prefix}{i+1}"
        score  = data.get("_priority", 0)
        stars  = _stars(score)
        name   = data.get("streamer", "?").upper()[:9]
        tier   = _get_tier(data)
        dur    = f"{_get_tiktok_dur(data)}s"
        age_h  = _age_hours(data.get("created_at", ""))
        age    = _age_str(data.get("created_at", ""))
        age_s  = "red" if age_h > 6 else ("yellow" if age_h > 2 else "dim")

        # Campaign column (kick_program / whop / clipaffiliates)
        rate = _get_rate(data)
        sub  = _get_submission(data)
        plat = (sub.get("platform") or data.get("campaign_platform") or "").lower()
        if plat == "kick_program" or rate >= 20:
            camp = f"[bold green]KICK ${rate:.0f}/1K[/bold green]"
        elif rate >= 5:
            camp = f"[green]{plat.upper()[:5] or 'CAMP'} ${rate:.0f}/1K[/green]"
        elif rate > 0:
            camp = f"[yellow]${rate:.2f}/1K[/yellow]"
        else:
            camp = "[dim]organic[/dim]"

        # Status badges — handle both old string and new nested dict schema
        def badge(platform):
            s = _get_post_status_str(data, platform)
            if s == "posted":  return "[green]✓[/green]"
            if s == "pending": return "[yellow]·[/yellow]"
            return "[dim]-[/dim]"

        # Submission badge — warn if posted but not submitted > 4h
        submitted = sub.get("submitted", False)
        has_sub_url = bool(sub.get("submission_url"))
        tk_posted = _get_post_status_str(data, "tiktok") == "posted"
        if submitted:
            sub_badge = "[green]✓[/green]"
        elif has_sub_url and tk_posted and age_h > 4:
            sub_badge = "[bold red]![/bold red]"   # unsubmitted warning
        elif has_sub_url:
            sub_badge = "[dim]○[/dim]"
        else:
            sub_badge = "[dim]-[/dim]"

        row_style = "on grey15" if is_sel else ""
        table.add_row(
            num, _tier_badge(tier), stars, name, dur, camp,
            f"[{age_s}]{age}[/{age_s}]",
            badge("tiktok"), badge("instagram"), sub_badge,
            style=row_style,
        )

    title = f"[bold]CLIP QUEUE[/bold] [dim]({len(clips)} clips)[/dim]"
    footer = Text()
    if message:
        footer.append(f"\n  {message}\n", style="green")
    footer.append("  ↑↓ navigate   P preview   A assign   C caption   S skip", style="dim")
    footer.append("   Enter = detail view   [red]![/red]=unsubmitted", style="dim")

    from rich.console import Group
    return Panel(Group(table, footer), title=title, border_style="cyan")

def _clip_views(c: dict) -> dict:
    """Get per-platform view counts from new or legacy schema."""
    # New schema: post_status.{platform}.views
    status = c.get("post_status") or {}
    views = {}
    for plat in ("tiktok", "instagram", "youtube"):
        entry = status.get(plat, {})
        if isinstance(entry, dict):
            views[plat] = entry.get("views", 0)
        else:
            views[plat] = (c.get("view_counts") or {}).get(plat, 0)
    return views

def _clip_earned(c: dict) -> float:
    earned = (c.get("earnings") or {}).get("estimated_total")
    return earned if earned is not None else c.get("estimated_earnings", 0.0)

def render_earnings(posted: list[dict]) -> Panel:
    total      = _total_earned(posted)
    today_str  = date.today().isoformat()
    this_month = date.today().strftime("%Y-%m")

    today_earned = sum(
        _clip_earned(c) for c in posted
        if c.get("created_at", "").startswith(today_str)
    )
    month_earned = sum(
        _clip_earned(c) for c in posted
        if c.get("created_at", "").startswith(this_month)
    )

    # Per-platform view totals
    tk_v  = sum(_clip_views(c).get("tiktok", 0)    for c in posted)
    ig_v  = sum(_clip_views(c).get("instagram", 0) for c in posted)
    yt_v  = sum(_clip_views(c).get("youtube", 0)   for c in posted)
    total_v = tk_v + ig_v + yt_v

    # Top clip by total views
    top_clip = None
    top_views = 0
    for c in posted:
        v = sum(_clip_views(c).values())
        if v > top_views:
            top_views = v
            top_clip = c

    lines = Text()
    lines.append("EARNINGS\n", style="bold yellow")
    lines.append(f" Today:      ", style="dim")
    lines.append(f"${today_earned:.2f}\n", style="green")
    lines.append(f" This month: ", style="dim")
    lines.append(f"${month_earned:.2f}\n", style="green")
    lines.append(f" All time:   ", style="dim")
    lines.append(f"${total:.2f}\n", style="bold green")

    lines.append("\nVIEWS\n", style="bold dim")
    lines.append(f" TikTok:   {tk_v:,}\n", style="dim")
    lines.append(f" Instagram:{ig_v:,}\n", style="dim")
    lines.append(f" YT Shorts:{yt_v:,}\n", style="dim")
    lines.append(f" Total:    {total_v:,}\n", style="bold")

    # Active campaigns
    try:
        from campaign_tracker import get_active_campaigns
        active = get_active_campaigns()
        if active:
            lines.append("\nACTIVE CAMPAIGNS\n", style="bold dim")
            for c in active[:4]:
                rate = c.get("rate_per_1k_views", 0)
                plat = c.get("platform", "").upper()[:5]
                name = (c.get("kick_channel") or c.get("streamer_slug") or "").upper()[:8]
                lines.append(f" ✓ {plat} {name} ${rate}/1K\n", style="green")
    except Exception:
        pass

    if top_clip and top_views > 0:
        lines.append("\nTOP CLIP\n", style="bold dim")
        label = top_clip.get("streamer", "?").upper()[:12]
        lines.append(f" {label}\n")
        lines.append(f" {top_views:,} views\n", style="bold")
        rate  = _get_rate(top_clip)
        earn  = round((top_views / 1000) * rate, 2)
        lines.append(f" Est: ${earn:.2f}\n", style="green")

    lines.append("\n[dim]U = update views[/dim]")

    return Panel(lines, title="[bold]EARNINGS[/bold]", border_style="yellow")

def _load_daemon_status() -> dict:
    try:
        with open(STATUS_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def _campaign_reminder_active(dismissed_until: float) -> bool:
    if time.time() < dismissed_until:
        return False
    reminder_hours = CONFIG.get("campaign_check_reminder_hours", 24)
    ds = _load_daemon_status()
    last_mod = ds.get("campaigns_last_modified")
    if not last_mod:
        return False
    try:
        age_h = (datetime.now() - datetime.fromisoformat(last_mod)).total_seconds() / 3600
        return age_h > reminder_hours
    except Exception:
        return False

def render_alert(alert: dict, sched: dict,
                 campaign_reminder: bool = False) -> Panel:
    t    = alert["type"]
    slug = alert.get("slug", "")
    data = alert.get("clip_data", {})
    plat = (alert.get("platform") or "").upper()
    slot = alert.get("slot", "")
    diff = alert.get("minutes_until")

    if t == "now":
        streamer = data.get("streamer", "").upper()
        caps = data.get("captions") or {}
        caption = (caps.get("tiktok") or data.get("tiktok_caption", ""))[:80]
        body = Text()
        body.append(f"  POST NOW — {plat} — {slot}  ", style="bold red")
        body.append(f"{streamer}\n", style="bold white")
        body.append(f'  "{caption}"\n', style="yellow")
        body.append("  [C] Copy Caption    [F] Open Folder    [M] Mark POSTED    [S] Skip", style="dim")
        return Panel(body, border_style="red", box=box.HEAVY)

    if t == "soon":
        streamer = data.get("streamer", "").upper()
        dur      = _get_tiktok_dur(data)
        caps     = data.get("captions") or {}
        caption  = (caps.get("tiktok") or data.get("tiktok_caption", ""))[:70]
        body = Text()
        body.append(f"  POST IN {diff} MIN — {plat} {slot} — ", style="bold yellow")
        body.append(f"{streamer} ({dur}s)\n", style="white")
        body.append(f'  "{caption}"\n', style="dim")
        body.append("  [C] Copy Caption    [F] Open Folder    [P] Preview", style="dim")
        return Panel(body, border_style="yellow", box=box.HEAVY)

    if t == "missed":
        body = Text()
        body.append(f"  MISSED — {plat} {slot}", style="bold red")
        body.append(f" — {abs(diff)} min ago. Press [1-9] to reschedule.\n", style="dim")
        return Panel(body, border_style="red")

    if t == "new_clip":
        score = data.get("_priority", 0)
        tier  = _get_tier(data)
        camp  = _campaign_label(data)
        body  = Text()
        body.append(f"  NEW CLIP — ", style="bold cyan")
        body.append(f"{_tier_badge(tier)} ", style="white")
        body.append(f"Priority {score:.0f}/100 — ", style="white")
        body.append(f"{data.get('streamer','').upper()} — ", style="bold")
        body.append(camp)
        body.append(" — [A] to assign", style="dim")
        return Panel(body, border_style="cyan")

    if campaign_reminder:
        body = Text()
        body.append("  CAMPAIGN CHECK — ", style="bold yellow")
        body.append("No campaign changes in >24h. Review campaigns.json? ", style="yellow")
        body.append("  [D] Dismiss 24h", style="dim")
        return Panel(body, border_style="yellow")

    # Idle
    nxt  = _next_slot_str(sched)
    n_q  = len(list(QUEUE_DIR.iterdir())) if QUEUE_DIR.exists() else 0
    body = Text()
    body.append(f"  All clear — Next: {nxt}   ", style="dim")
    body.append(f"Queue: {n_q} clips", style="dim")
    body.append("   ↑↓ navigate   P preview   A assign   Enter detail   Q quit", style="dim")
    return Panel(body, border_style="dim green", box=box.HORIZONTALS)

def render_detail(clip_dir: Path, data: dict, message: str = "") -> Panel:
    streamer = data.get("streamer", "?").upper()
    specs    = data.get("video_specs") or {}
    hype     = specs.get("hype_score") or data.get("hype_score", 0)
    tier     = specs.get("hype_tier") or data.get("hype_tier", 2)
    dur_tk   = _get_tiktok_dur(data)
    dur_sh   = int((data.get("video_specs") or {}).get("shorts_duration_seconds", 0))
    viewers  = specs.get("viewer_count") or data.get("viewer_count", 0)
    triggers = " + ".join(specs.get("hype_reasons") or data.get("hype_reasons", ["?"]))
    overlay  = specs.get("hook_overlay_applied", False)
    status   = data.get("post_status") or {}
    sub      = _get_submission(data)

    def _s(platform):
        return ("[green]DONE ✓[/green]"
                if _get_post_status_str(data, platform) == "posted"
                else "[yellow]PENDING[/yellow]")

    caps    = data.get("captions") or {}
    caption = _build_full_caption(data)
    hook    = caps.get("hook_text_overlay") or data.get("hook_text_overlay", "")
    ig_cap  = caps.get("instagram") or data.get("instagram_caption", "")

    copied = ""
    if HAS_PYPERCLIP:
        try:
            pyperclip.copy(caption)
            copied = " [green](copied ✓)[/green]"
        except Exception:
            pass

    score = data.get("_priority", _priority_score(data))

    body = Text()
    body.append(f"\n  {streamer}", style="bold white")
    body.append(f"  {_tier_badge(tier)}  ", style="white")
    body.append(f"Hype {hype:.1f}  •  TikTok {dur_tk}s", style="dim")
    if dur_sh:
        body.append(f"  •  Shorts {dur_sh}s", style="dim")
    body.append(f"  •  {viewers:,} viewers", style="dim")
    body.append(f"\n  Trigger: {triggers}\n", style="dim")
    body.append(f"  Priority: {score:.0f}/100   ", style="dim")
    body.append(_campaign_label(data))

    # Overlay status
    body.append("\n  Hook Overlay: ", style="bold")
    if overlay:
        body.append("[green]✓ Applied[/green]")
    else:
        body.append("[red]NOT APPLIED[/red]")
    body.append("\n\n")

    if hook:
        body.append("  HOOK TEXT: ", style="bold yellow")
        body.append(f'"{hook}"\n\n', style="yellow")

    body.append("  ─── TIKTOK CAPTION ─────────────────────────────────────────\n", style="dim")
    body.append(f"  {caption}{copied}\n", style="yellow")
    body.append("  ────────────────────────────────────────────────────────────\n\n", style="dim")

    if ig_cap:
        body.append("  ─── INSTAGRAM CAPTION ──────────────────────────────────────\n", style="dim")
        body.append(f"  {ig_cap}\n", style="cyan")
        body.append("  ────────────────────────────────────────────────────────────\n\n", style="dim")

    body.append("  Platform status:\n", style="bold")
    body.append(f"    TikTok:    {_s('tiktok')}\n")
    body.append(f"    Instagram: {_s('instagram')}\n")
    body.append(f"    YouTube:   {_s('youtube')}\n")

    # Campaign submission section
    body.append("\n  Campaign submission:\n", style="bold")
    sub_url = sub.get("submission_url")
    submitted = sub.get("submitted", False)
    if sub_url:
        body.append(f"    URL: {sub_url[:60]}\n", style="dim")
        if submitted:
            body.append(f"    Status: [green]✓ SUBMITTED ({sub.get('submitted_at','')[:10]})[/green]\n")
        else:
            body.append("    Status: [red]NOT SUBMITTED — [O] open, [M] mark done[/red]\n")
    else:
        body.append("    No submission URL set for this campaign.\n", style="dim")

    if message:
        body.append(f"\n  {message}\n", style="bold green")

    body.append("\n  [T] TikTok posted   [I] Instagram posted   [Y] YouTube posted   [A] All\n", style="bold")
    body.append("  [O] Open submission URL   [M] Mark submitted\n", style="bold cyan")
    body.append("  [C] Copy caption   [F] Open folder   [P] Preview   [S] Skip   [B] Back\n", style="dim")

    title = f"[cyan]{clip_dir.name}[/cyan]"
    return Panel(body, title=title, border_style="cyan")

def build_layout(sched: dict, clips: list[tuple[Path, dict]],
                 posted: list[dict], selected: int,
                 alert: dict, message: str,
                 campaign_reminder: bool = False) -> Layout:
    clips_by_slug = {d.name: data for d, data in clips}
    # Also include posted clips in slug lookup for schedule display
    for c in posted:
        s = c.get("slug")
        if s:
            clips_by_slug[s] = c

    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="body"),
        Layout(name="alert", size=4),
    )
    layout["body"].split_row(
        Layout(name="schedule", ratio=25),
        Layout(name="queue",    ratio=47),
        Layout(name="earnings", ratio=28),
    )
    layout["header"].update(render_header(sched))
    layout["schedule"].update(render_schedule(sched, clips_by_slug))
    layout["queue"].update(render_queue(clips, selected, message))
    layout["earnings"].update(render_earnings(posted))
    layout["alert"].update(render_alert(alert, sched, campaign_reminder=campaign_reminder))
    return layout

def build_detail_layout(sched: dict, clip_dir: Path, data: dict,
                        posted: list[dict], alert: dict, message: str,
                        campaign_reminder: bool = False) -> Layout:
    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="body"),
        Layout(name="alert", size=4),
    )
    layout["body"].split_row(
        Layout(name="detail", ratio=70),
        Layout(name="earnings", ratio=30),
    )
    clips_by_slug = {}
    layout["header"].update(render_header(sched))
    layout["detail"].update(render_detail(clip_dir, data, message))
    layout["earnings"].update(render_earnings(posted))
    layout["alert"].update(render_alert(alert, sched, campaign_reminder=campaign_reminder))
    return layout

# ─── Update views interactive ─────────────────────────────────────────────────

def update_views_interactive(posted: list[dict]) -> str:
    """Walk through posted clips and prompt for view count updates. Returns summary."""
    if not posted:
        return "No posted clips to update."
    updated = 0
    console.print("\n[bold]Update view counts[/bold] — press Enter to skip\n")
    for data in posted:
        clip_dir_name = data.get("slug", "?")
        clip_dir      = POSTED_DIR / clip_dir_name
        streamer      = data.get("streamer", "?").upper()
        created       = data.get("created_at", "")[:10]
        sub           = data.get("campaign_submission") or {}
        camp_name     = sub.get("campaign_name") or data.get("campaign_name", "no campaign")
        rate          = _get_rate(data)
        status        = data.get("post_status") or {}
        changed       = False

        console.print(f"\n[bold]{streamer}[/bold] — {created} — {camp_name}")
        for platform in ["tiktok", "instagram", "youtube"]:
            if _get_post_status_str(data, platform) != "posted":
                continue
            # Read current views from nested or legacy schema
            entry   = status.get(platform, {})
            current = (entry.get("views", 0) if isinstance(entry, dict)
                       else (data.get("view_counts") or {}).get(platform, 0))
            raw = console.input(
                f"  {platform.capitalize()} (current: [cyan]{current:,}[/cyan]): "
            ).strip()
            if raw:
                try:
                    new_v = int(raw.replace(",", ""))
                    # Write to nested schema
                    if isinstance(entry, dict):
                        entry["views"] = new_v
                        status[platform] = entry
                    else:
                        vc = data.setdefault("view_counts", {})
                        vc[platform] = new_v
                    changed = True
                except ValueError:
                    pass

        if changed:
            data["post_status"] = status
            total_v = sum(_clip_views(data).values())
            est = round((total_v / 1000) * rate, 4)
            earnings = data.setdefault("earnings", {})
            earnings["estimated_total"] = est
            data["earnings"] = earnings
            save_post_data(clip_dir, data)
            console.print(f"  [green]✓ Saved — est. ${est:.2f}[/green]")
            updated += 1

    return f"Updated {updated} clip(s)."

# ─── Main dashboard ───────────────────────────────────────────────────────────

def run():
    if not HAS_READCHAR:
        print("Install readchar for keyboard navigation:  pip install readchar")
        print("Falling back to input() mode (limited).")

    # Ensure dirs exist
    for d in [QUEUE_DIR, POSTED_DIR, ARCHIVED_DIR]:
        d.mkdir(parents=True, exist_ok=True)

    # State
    sched     = load_schedule()
    clips     = load_queue_clips()
    posted    = load_posted_clips()
    selected  = 0
    view      = "queue"       # "queue" | "detail"
    message   = ""
    running   = True
    prev_slugs: set[str] = {d.name for d, _ in clips}
    new_clip_alert_until       = 0.0
    new_clip_data: dict        = {}
    campaign_reminder_dismissed_until = 0.0

    key_q: queue.Queue[str] = queue.Queue()

    def _keyboard_thread():
        while running:
            try:
                if HAS_READCHAR:
                    k = readchar.readkey()
                else:
                    k = input()
                key_q.put(k)
            except Exception:
                break

    kt = threading.Thread(target=_keyboard_thread, daemon=True)
    kt.start()

    def _refresh_data():
        nonlocal clips, posted, sched, prev_slugs, new_clip_alert_until, new_clip_data
        clips  = load_queue_clips()
        posted = load_posted_clips()
        sched  = load_schedule()

        # Detect new high-priority clips
        cur_slugs = {d.name for d, _ in clips}
        new_slugs = cur_slugs - prev_slugs
        for slug in new_slugs:
            for d, data in clips:
                if d.name == slug:
                    score = data.get("_priority", 0)
                    if score >= NEW_CLIP_NOTIFY_SCORE:
                        new_clip_data = data
                        new_clip_alert_until = time.time() + 30
                        _notify("🔥 New Kick Clip!",
                                f"{data.get('streamer','').upper()} — Priority {score:.0f}/100",
                                tag=slug, urgent=True)
        prev_slugs = cur_slugs

    def _current_alert() -> dict:
        if time.time() < new_clip_alert_until and new_clip_data:
            return {"type": "new_clip", "clip_data": new_clip_data,
                    "platform": None, "slot": None, "slug": None,
                    "minutes_until": None}
        clips_by_slug = {d.name: data for d, data in clips}
        alert = _detect_alert(sched, clips_by_slug)
        # Trigger notifications for "now" and "soon"
        if alert["type"] == "now":
            _notify("🔔 Post now!", f"{alert['platform'].upper()} {alert['slot']}",
                    tag=f"now-{alert['slot']}", urgent=True)
        elif alert["type"] == "soon":
            _notify(f"⚠ Post in {alert['minutes_until']} min",
                    f"{alert['platform'].upper()} {alert['slot']}",
                    tag=f"soon-{alert['slot']}")
        return alert

    def _render() -> Layout:
        alert    = _current_alert()
        reminder = _campaign_reminder_active(campaign_reminder_dismissed_until)
        if view == "detail" and 0 <= selected < len(clips):
            clip_dir, data = clips[selected]
            return build_detail_layout(sched, clip_dir, data, posted, alert,
                                       message, campaign_reminder=reminder)
        else:
            return build_layout(sched, clips, posted, selected, alert,
                                message, campaign_reminder=reminder)

    # ── main loop ───────────────────────────────────────────────────────────
    with Live(_render(), screen=True, refresh_per_second=1) as live:

        def _auto_refresh():
            while running:
                _refresh_data()
                live.update(_render())
                time.sleep(30)

        rt = threading.Thread(target=_auto_refresh, daemon=True)
        rt.start()

        while running:
            live.update(_render())
            try:
                key = key_q.get(timeout=1.0)
            except queue.Empty:
                continue

            message = ""
            HAS_RC  = HAS_READCHAR

            # ── queue view keys ─────────────────────────────────────────────
            if view == "queue":
                if HAS_RC and key == readchar.key.UP:
                    selected = max(0, selected - 1)
                elif HAS_RC and key == readchar.key.DOWN:
                    selected = min(len(clips) - 1, selected + 1) if clips else 0
                elif key in ("\r", "\n", readchar.key.ENTER if HAS_RC else "\r"):
                    if clips:
                        view = "detail"
                elif key.lower() == "q":
                    running = False
                elif key.lower() == "p":
                    if clips and 0 <= selected < len(clips):
                        _preview_clip(clips[selected][0])
                        message = "Opening preview…"
                elif key.lower() == "f":
                    if clips and 0 <= selected < len(clips):
                        _open_folder(clips[selected][0])
                        message = "Opened folder."
                elif key.lower() == "c":
                    if clips and 0 <= selected < len(clips):
                        ok = _copy_caption(clips[selected][1])
                        message = "Caption copied to clipboard." if ok else "pyperclip not installed."
                elif key.lower() == "a":
                    if clips and 0 <= selected < len(clips):
                        clip_dir, data = clips[selected]
                        idx = _next_empty_slot(sched, "tiktok")
                        if idx is not None:
                            assign_to_slot(sched, "tiktok", idx, clip_dir.name)
                            slot_time = TIKTOK_SLOTS[idx]
                            message = f"Assigned to TikTok {slot_time}."
                        else:
                            message = "No empty TikTok slots today."
                elif key.lower() == "s":
                    if clips and 0 <= selected < len(clips):
                        clip_dir, _ = clips[selected]
                        _move_to_archived(clip_dir)
                        _refresh_data()
                        selected = max(0, min(selected, len(clips) - 1))
                        message = "Clip archived."
                elif key.lower() == "u":
                    # Suspend Live for interactive input
                    live.stop()
                    msg = update_views_interactive(posted)
                    posted = load_posted_clips()
                    live.start()
                    message = msg
                elif key.isdigit() and key != "0":
                    if clips and 0 <= selected < len(clips):
                        slot_num = int(key) - 1
                        clip_dir, _ = clips[selected]
                        if assign_to_slot(sched, "tiktok", slot_num, clip_dir.name):
                            message = f"Assigned to TikTok slot {key}."
                        else:
                            message = f"Slot {key} is not available."

            # ── detail view keys ────────────────────────────────────────────
            elif view == "detail":
                if key.lower() in ("b", "\x1b"):
                    view = "queue"
                elif key.lower() == "p":
                    if clips and 0 <= selected < len(clips):
                        _preview_clip(clips[selected][0])
                        message = "Opening preview…"
                elif key.lower() == "f":
                    if clips and 0 <= selected < len(clips):
                        _open_folder(clips[selected][0])
                        message = "Opened folder."
                elif key.lower() == "c":
                    if clips and 0 <= selected < len(clips):
                        ok = _copy_caption(clips[selected][1])
                        message = "Caption copied." if ok else "pyperclip not installed."
                elif key.lower() in ("t", "i", "y", "a"):
                    if clips and 0 <= selected < len(clips):
                        clip_dir, data = clips[selected]
                        plat_map = {"t": ["tiktok"], "i": ["instagram"],
                                    "y": ["youtube"], "a": ["tiktok", "instagram", "youtube"]}
                        platforms = plat_map[key.lower()]
                        for p in platforms:
                            data = _mark_platform(clip_dir, data, p)
                            mark_slot_posted(sched, p if p != "youtube" else "tiktok", clip_dir.name)

                        any_posted = any(
                            _get_post_status_str(data, p) == "posted"
                            for p in ["tiktok", "instagram", "youtube"]
                        )
                        if any_posted and clip_dir.parent == QUEUE_DIR:
                            clip_dir = _move_to_posted(clip_dir)

                        done = " + ".join(p.upper() for p in platforms)
                        message = f"✓ {done} marked as posted."
                        _refresh_data()

                        all_done = all(
                            _get_post_status_str(data, p) == "posted"
                            for p in ["tiktok", "instagram", "youtube"]
                        )
                        if all_done:
                            view = "queue"
                            selected = max(0, min(selected, len(clips) - 1))

                elif key.lower() == "o":
                    # Open campaign submission URL
                    if clips and 0 <= selected < len(clips):
                        _, data = clips[selected]
                        if _open_submission_url(data):
                            sub = _get_submission(data)
                            message = f"Opened: {(sub.get('submission_url') or '')[:60]}"
                        else:
                            message = "No submission URL for this campaign."

                elif key.lower() == "m":
                    # In detail view: mark campaign as submitted
                    if clips and 0 <= selected < len(clips):
                        clip_dir, data = clips[selected]
                        sub = _get_submission(data)
                        if sub.get("submission_url"):
                            data = _mark_campaign_submitted(clip_dir, data)
                            _refresh_data()
                            message = "✓ Campaign marked as submitted."
                        else:
                            message = "No submission URL — nothing to mark."

                elif key.lower() == "s":
                    if clips and 0 <= selected < len(clips):
                        clip_dir, _ = clips[selected]
                        _move_to_archived(clip_dir)
                        _refresh_data()
                        selected = max(0, min(selected, len(clips) - 1))
                        view    = "queue"
                        message = "Clip archived."

            # ── Global keys (any view) ──────────────────────────────────────

            # [D] dismiss campaign reminder for 24h
            if key.lower() == "d":
                campaign_reminder_dismissed_until = time.time() + 86400
                message = "Campaign reminder dismissed for 24h."

            # Alert bar [M] shortcut: mark alert clip as TikTok posted
            # Only fires when not in detail view (detail view uses its own [M] above)
            if key.lower() == "m" and view != "detail":
                alert = _current_alert()
                if alert["type"] in ("now", "soon") and alert["slug"]:
                    for idx, (clip_dir, data) in enumerate(clips):
                        if clip_dir.name == alert["slug"]:
                            data = _mark_platform(clip_dir, data, "tiktok")
                            mark_slot_posted(sched, "tiktok", clip_dir.name)
                            if clip_dir.parent == QUEUE_DIR:
                                _move_to_posted(clip_dir)
                            _refresh_data()
                            message = f"✓ TikTok posted — {alert['slug']}"
                            break

        # Clean up
        running = False


if __name__ == "__main__":
    run()
