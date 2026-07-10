"""
main.py — Kick stream auto-clipper entry point.

Default mode (campaign-driven daemon):
    python main.py
    Starts the watchlist daemon: reads campaigns.json, polls campaign
    streamers every 90s, spins up full monitors when they go live.
    No clips are made for streamers not in campaigns.json.

Single-streamer test mode:
    python main.py --streamer n3on
    Runs the full stack on one channel — useful for testing clipping
    and caption generation before adding a real campaign.

Other:
    python main.py --auth-youtube     YouTube OAuth setup
    python main.py --list             Show active campaigns
"""

import sys
import os
import time
import threading
import argparse

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    # Ensure ffmpeg is findable on Windows
    _FFMPEG_DIRS = [
        
        r"C:\ffmpeg\bin",
        r"C:\Program Files\ffmpeg\bin",
    ]
    for _d in _FFMPEG_DIRS:
        if os.path.isfile(os.path.join(_d, "ffmpeg.exe")) and _d not in os.environ.get("PATH", ""):
            os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")
            print(f"[Init] Added ffmpeg to PATH: {_d}")
            break


def parse_args():
    p = argparse.ArgumentParser(description="Kick stream auto-clipper")
    p.add_argument("--streamer",     help="Single-streamer test mode: Kick channel slug")
    p.add_argument("--chat-test",    action="store_true",
                   help="Show live chat stats without making clips (use with --streamer)")
    p.add_argument("--auth-youtube", action="store_true",
                   help="Run YouTube OAuth setup and exit")
    p.add_argument("--list",         action="store_true",
                   help="Show active campaigns and exit")
    return p.parse_args()


# ─── Single-streamer test mode ────────────────────────────────────────────────

def run_single(streamer: str, chat_test: bool):
    from config import CONFIG
    from monitor import StreamState, KickMonitor, ClipPipeline, SpikeDetector

    print(f"""
╔══════════════════════════════════════════╗
║       KICK CLIPPER — SINGLE STREAMER     ║
╠══════════════════════════════════════════╣
║  Streamer : {streamer:<28} ║
║  Output   : {CONFIG['output_dir']:<28} ║
║  YouTube  : {'ENABLED' if CONFIG['youtube_upload_enabled'] else 'DISABLED':<28} ║
╚══════════════════════════════════════════╝
""")

    state    = StreamState(streamer, "kick")
    kick_mon = KickMonitor(state)

    threading.Thread(target=kick_mon.poll_viewer_count, daemon=True).start()
    threading.Thread(target=kick_mon.connect_chat, daemon=True).start()

    if chat_test:
        print("[Chat Test] Showing live stats. Press Ctrl+C to stop.\n")
        try:
            while True:
                vel    = state.chat_velocity()
                ratio  = state.viewer_spike_ratio()
                status = f"{state.current_viewers:,} viewers" if state.current_viewers else "OFFLINE"
                print(f"\r  {streamer} | {status} (x{ratio:.2f}) | {vel:.1f} msg/s    ", end="")
                time.sleep(1)
        except KeyboardInterrupt:
            print("\n[Chat Test] Stopped.")
        return

    pipeline = ClipPipeline(state, kick_monitor=kick_mon)
    threading.Thread(target=kick_mon.ensure_buffer_running, daemon=True).start()

    if CONFIG.get("youtube_upload_enabled"):
        from youtube_uploader import start_queue_worker
        start_queue_worker()

    detector = SpikeDetector(state, pipeline)
    print("[Main] Monitoring. Press Ctrl+C to stop.\n")
    try:
        detector.run()
    except KeyboardInterrupt:
        print(f"\n[Main] Stopped. Clips: {state.clips_made}")
        print(f"[Main] Output: {CONFIG['output_dir']}")


# ─── Campaign daemon mode ─────────────────────────────────────────────────────

def run_daemon():
    from config import CONFIG
    from youtube_uploader import start_queue_worker

    if CONFIG.get("youtube_upload_enabled"):
        start_queue_worker()
        print("[Main] YouTube queue worker started.")

    from watchlist_daemon import run as daemon_run
    daemon_run()   # blocks until Ctrl+C


# ─── Entry point ─────────────────────────────────────────────────────────────

def main():
    args = parse_args()

    if args.auth_youtube:
        from youtube_uploader import _get_credentials
        _get_credentials()
        return

    if args.list:
        from campaign_tracker import get_active_campaigns
        campaigns = get_active_campaigns()
        if not campaigns:
            print("\nNo active campaigns. Use: python campaign_tracker.py --add")
            return
        print(f"\n{'CHANNEL':<16} {'PLATFORM':<14} {'RATE/1K':>8}  {'CAMPAIGN NAME'}")
        print("─" * 65)
        for c in campaigns:
            ch   = (c.get("kick_channel") or c.get("streamer_slug") or "?")[:14]
            plat = c.get("platform", "")[:12]
            rate = f"${c.get('rate_per_1k_views', 0):.2f}"
            name = c.get("campaign_name", "")[:30]
            print(f"  {ch:<14} {plat:<14} {rate:>8}  {name}")
        print(f"\n{len(campaigns)} active campaign(s)")
        return

    if args.streamer:
        run_single(args.streamer, chat_test=args.chat_test)
        return

    # Default: campaign-driven daemon
    run_daemon()


if __name__ == "__main__":
    main()
