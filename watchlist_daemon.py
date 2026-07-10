"""
watchlist_daemon.py — Lightweight campaign-driven stream monitor.

Architecture:
  1. Reads campaigns.json on startup and every 5 minutes.
  2. Polls Kick API every 90 seconds for live status of campaign streamers ONLY.
  3. When a campaign streamer goes live → spawns a full ActiveMonitor instance.
  4. When the stream ends → cleanly shuts it down, logs clip summary.
  5. Writes status/daemon_status.json every poll cycle (dashboard reads this).
  6. Sends desktop notifications via plyer when streamers go live/offline.

No streamers are hardcoded. The watchlist is derived entirely from campaigns.json.
"""

import json
import sys
import os
import time
import threading
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, str(Path(__file__).parent))
from config import CONFIG

try:
    from plyer import notification as _plyer
    HAS_PLYER = True
except ImportError:
    HAS_PLYER = False

STATUS_DIR  = Path("status")
STATUS_FILE = STATUS_DIR / "daemon_status.json"

POLL_INTERVAL        = CONFIG.get("poll_interval_seconds", 90)
MAX_MONITORS         = CONFIG.get("max_concurrent_monitors", 5)
CAMPAIGN_RELOAD_SECS = 300   # reload campaigns.json every 5 minutes

_KICK_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _kick_live_info(kick_channel: str) -> tuple[str, int]:
    """Returns (state, viewer_count) where state is 'live' | 'offline' | 'blocked'.
    'blocked' = Kick rate-limited us (HTTP 403); the caller backs off instead of
    treating it as offline."""
    import requests
    try:
        r = requests.get(
            f"https://kick.com/api/v2/channels/{kick_channel}",
            headers=_KICK_HEADERS, timeout=10
        )
        if r.status_code == 403:
            return "blocked", 0
        if r.status_code == 200:
            ls = r.json().get("livestream")
            if ls:
                return "live", ls.get("viewer_count", 0)
            return "offline", 0
    except Exception:
        pass
    return "offline", 0


def _poll_channels(channels: list[str]) -> tuple[dict[str, int], int]:
    """
    Poll all campaign channels in parallel.
    Returns ({kick_channel: viewer_count}, blocked_count). viewers is 0 for
    offline/error; blocked_count is how many requests Kick rate-limited (403).
    """
    results: dict[str, int] = {}
    blocked = 0
    with ThreadPoolExecutor(max_workers=min(len(channels), 8)) as ex:
        futures = {ex.submit(_kick_live_info, ch): ch for ch in channels}
        for fut in as_completed(futures):
            ch = futures[fut]
            try:
                state, viewers = fut.result()
                if state == "blocked":
                    blocked += 1
                results[ch] = viewers if state == "live" else 0
            except Exception:
                results[ch] = 0
    return results, blocked


def _notify(title: str, message: str, urgent: bool = False):
    if not HAS_PLYER:
        return
    try:
        _plyer.notify(title=title, message=message,
                      app_name="Kick Clipper", timeout=0 if urgent else 8)
    except Exception:
        pass


# ─── Daemon ──────────────────────────────────────────────────────────────────

class WatchlistDaemon:
    """
    Main daemon class. Call .run() to start the blocking poll loop.
    Each active monitor runs in background threads (started by ActiveMonitor.start()).
    """

    def __init__(self):
        from monitor import ActiveMonitor
        self._ActiveMonitor = ActiveMonitor

        self._monitors: dict[str, object] = {}   # kick_channel → ActiveMonitor
        self._lock     = threading.Lock()
        self._running  = True

        self._campaigns:     dict[str, dict] = {}  # kick_channel → campaign
        self._last_campaign_reload = 0.0
        self._backoff = 0   # seconds; grows when Kick rate-limits us, resets when clear

        STATUS_DIR.mkdir(parents=True, exist_ok=True)
        self._reload_campaigns()

    # ── Campaign management ───────────────────────────────────────────────────

    def _reload_campaigns(self):
        """Re-read campaigns.json and update the watchlist. Only live_kick campaigns are monitored."""
        try:
            from campaign_tracker import get_active_campaigns
            active = get_active_campaigns()
        except Exception as e:
            print(f"[Daemon] Campaign load error: {e}")
            return

        new_watch: dict[str, dict] = {}
        for c in active:
            # Only monitor campaigns explicitly typed as live_kick
            # Manual campaigns (VOD clips, etc.) are ignored by the daemon
            if c.get("campaign_type", "live_kick") != "live_kick":
                continue
            ch = c.get("kick_channel") or c.get("streamer_slug")
            if ch:
                # If multiple campaigns for the same channel, keep highest-rate one
                existing = new_watch.get(ch)
                if existing is None or c.get("rate_per_1k_views", 0) > existing.get("rate_per_1k_views", 0):
                    new_watch[ch] = c

        if new_watch != self._campaigns:
            added   = set(new_watch) - set(self._campaigns)
            removed = set(self._campaigns) - set(new_watch)
            if added:
                print(f"[Daemon] Watchlist +(add): {', '.join(sorted(added))}")
            if removed:
                print(f"[Daemon] Watchlist -(remove): {', '.join(sorted(removed))}")
                # Stop monitors for channels that are no longer in any active campaign
                for ch in removed:
                    self._stop_monitor(ch, reason="campaign deactivated")
            self._campaigns = new_watch

        self._last_campaign_reload = time.time()
        print(f"[Daemon] Watchlist: {len(self._campaigns)} campaign channels")

    # ── Poll loop ─────────────────────────────────────────────────────────────

    def run(self):
        print(f"""
╔══════════════════════════════════════════════╗
║   KICK CLIPPER — Campaign Watchlist Daemon   ║
╠══════════════════════════════════════════════╣
║  Poll interval : {POLL_INTERVAL}s{"":>24} ║
║  Max monitors  : {MAX_MONITORS}{"":>25} ║
║  Campaigns     : {len(self._campaigns)}{"":>25} ║
╚══════════════════════════════════════════════╝
""")
        while self._running:
            # One bad poll cycle must never kill the whole daemon.
            try:
                # Periodically reload campaigns
                if time.time() - self._last_campaign_reload > CAMPAIGN_RELOAD_SECS:
                    self._reload_campaigns()

                channels = list(self._campaigns.keys())
                if not channels:
                    print("[Daemon] No active campaigns — nothing to poll. "
                          "Add campaigns with: python campaign_tracker.py --add")
                    self._write_status({})
                    self._sleep(POLL_INTERVAL)
                    continue

                counts, blocked = _poll_channels(channels)

                # Rate-limit backoff: if Kick is 403-blocking most requests, stop
                # hammering it (that's what broke stream capture) and back off with
                # exponential growth until it clears.
                if blocked >= max(1, len(channels) // 2):
                    self._backoff = min(self._backoff * 2 if self._backoff else 30, 600)
                    print(f"[Daemon] Kick rate-limited ({blocked}/{len(channels)} blocked) "
                          f"— backing off {self._backoff}s")
                    self._write_status(counts)
                    self._sleep(self._backoff)
                    continue
                self._backoff = 0

                n_live = sum(1 for v in counts.values() if v > 0)
                print(f"[Daemon] Poll done — {n_live}/{len(channels)} campaign streamers live  "
                      f"({datetime.now().strftime('%H:%M:%S')})")

                self._reconcile(counts)
                self._write_status(counts)
                self._sleep(POLL_INTERVAL)
            except Exception as e:
                print(f"[Daemon] Poll cycle error (continuing): {e}")
                self._sleep(POLL_INTERVAL)

    def _sleep(self, seconds: float):
        """Sleep in short chunks so Ctrl+C / shutdown is responsive."""
        end = time.time() + seconds
        while self._running and time.time() < end:
            time.sleep(min(1.0, max(0.0, end - time.time())))

    def _reconcile(self, counts: dict[str, int]):
        """Start monitors for live streamers, stop for offline ones.

        On-niche streamers (campaign content_category == dashboard_primary_niche, e.g.
        OSRS) get priority for the limited monitor slots: considered first, and if all
        slots are full an on-niche streamer BUMPS an off-niche monitor. So the moment
        Odablock goes live, the bot drops a gambling/variety stream to focus him."""
        primary = str(CONFIG.get("dashboard_primary_niche", "")).lower()

        def is_niche(ch: str) -> bool:
            if not primary:
                return False
            return str(self._campaigns.get(ch, {}).get("content_category", "")).lower() == primary

        with self._lock:
            # Stop offline streamers
            for ch in list(self._monitors.keys()):
                if counts.get(ch, 0) == 0:
                    self._stop_monitor(ch)

            # Consider live streamers on-niche first, then by viewer count
            live = sorted(((ch, v) for ch, v in counts.items() if v > 0),
                          key=lambda x: (not is_niche(x[0]), -x[1]))

            for ch, viewers in live:
                if ch in self._monitors:
                    continue
                if len(self._monitors) >= MAX_MONITORS:
                    if is_niche(ch):
                        victim = next((m for m in self._monitors if not is_niche(m)), None)
                        if victim is None:
                            continue  # all slots already on-niche
                        print(f"[Daemon] Prioritising on-niche {ch} — bumping {victim}")
                        self._stop_monitor(victim, reason="bumped for on-niche streamer")
                    else:
                        print(f"[Daemon] At max monitors ({MAX_MONITORS}) — skipping {ch}")
                        continue
                self._start_monitor(ch, viewers)

    def _start_monitor(self, kick_channel: str, viewers: int):
        campaign = self._campaigns.get(kick_channel, {})
        try:
            mon = self._ActiveMonitor(kick_channel, campaign)
            mon.start()
            self._monitors[kick_channel] = mon
            rate_str = f"${campaign.get('rate_per_1k_views', 0)}/1K" if campaign else "no campaign"
            print(f"[Daemon] ▶ Started: {kick_channel} ({viewers:,} viewers | {rate_str})")
            _notify(f"🔴 {kick_channel} is LIVE!",
                    f"{viewers:,} viewers — {campaign.get('campaign_name', '')}",
                    urgent=True)
        except Exception as e:
            print(f"[Daemon] Failed to start monitor for {kick_channel}: {e}")

    def _stop_monitor(self, kick_channel: str, reason: str = "went offline"):
        mon = self._monitors.pop(kick_channel, None)
        if not mon:
            return
        clips = getattr(mon, "clips_made", 0)
        try:
            mon.stop()
        except Exception:
            pass
        print(f"[Daemon] ⬛ Stopped: {kick_channel} ({reason} | {clips} clips this stream)")
        if clips > 0:
            _notify(f"⬛ {kick_channel} offline",
                    f"{clips} clip{'s' if clips != 1 else ''} queued this stream")

    # ── Status file ──────────────────────────────────────────────────────────

    def _write_status(self, counts: dict[str, int]):
        with self._lock:
            active_info = []
            for ch, mon in self._monitors.items():
                active_info.append({
                    "kick_channel":   ch,
                    "campaign_name":  getattr(mon, "_campaign", {}).get("campaign_name", ""),
                    "rate_per_1k":    getattr(mon, "_campaign", {}).get("rate_per_1k_views", 0),
                    "viewers":        getattr(mon, "viewers", 0),
                    "clips_made":     getattr(mon, "clips_made", 0),
                    "chat_velocity":  round(getattr(mon, "chat_velocity", 0.0), 2),
                })

        # Compute last campaign modification time for reminder logic
        last_modified = None
        try:
            campaigns_path = Path(__file__).parent / "campaigns.json"
            if campaigns_path.exists():
                last_modified = datetime.fromtimestamp(campaigns_path.stat().st_mtime).isoformat()
        except Exception:
            pass

        status = {
            "updated_at":              datetime.now().isoformat(),
            "poll_interval_seconds":   POLL_INTERVAL,
            "watchlist_size":          len(self._campaigns),
            "live_count":              sum(1 for v in counts.values() if v > 0),
            "active_monitors":         active_info,
            "total_clips_session":     sum(a["clips_made"] for a in active_info),
            "campaigns_last_modified": last_modified,
        }
        try:
            with open(STATUS_FILE, "w") as f:
                json.dump(status, f, indent=2)
        except Exception:
            pass

    def shutdown(self):
        self._running = False
        with self._lock:
            for ch in list(self._monitors.keys()):
                self._stop_monitor(ch, reason="daemon shutdown")
        print("[Daemon] Shutdown complete.")


# ─── Entry point ─────────────────────────────────────────────────────────────

def run():
    daemon = WatchlistDaemon()
    try:
        daemon.run()
    except KeyboardInterrupt:
        print("\n[Daemon] Ctrl+C received — shutting down...")
        daemon.shutdown()


if __name__ == "__main__":
    try:
        from runtime_log import setup_logging
        _lf = setup_logging("daemon")
        if _lf:
            print(f"[Daemon] Logging to {_lf}")
    except Exception:
        pass
    run()
