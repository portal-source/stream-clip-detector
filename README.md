# stream-clip-detector

A Python system that watches live streams on **Kick** (and Twitch), detects hype
moments as they happen, and automatically cuts them into ready-to-post vertical
clips. I built it because clipping streams by hand was eating hours every day —
this runs unattended and hands me a queue of finished reels instead.

This is a real tool I run daily, not a demo. It's tuned for my own workflow
(Windows, OSRS/variety streamers), and it shows: there are no tests, some
settings are opinionated defaults, and the dashboards are built for one user — me.

## What it actually does

1. **Watches streams** — polls the Kick API for live status; a watchlist daemon
   (`watchlist_daemon.py`) spins up a monitor per streamer from a campaign list.
2. **Detects hype** with three signals in `monitor.py`:
   - **chat velocity z-scores** — messages/sec compared against a rolling
     baseline, so a normally-quiet chat spiking matters more than a busy one
   - **viewer-count spikes** against the rolling average
   - **audio spike analysis** on the stream itself, with keyword triggers
     ("clip it" spam) as a booster — and softeners to kill AFK-with-loud-music
     false positives
3. **Clips and edits** — captures the last ~30s via streamlink/ffmpeg, then
   builds a 9:16 reel with a title card and chat overlay burned in.
4. **Queues for posting** — clips land in a priority queue (`posting_queue.py`,
   `dashboard.py`, `web_dashboard.py` for a browser view) for human review;
   YouTube upload (`youtube_uploader.py`) is optional and off by default.
5. **Learns** — `performance_tracker.py` records how posted clips actually
   performed to inform which streamers/moments/hooks are worth clipping, and
   `earnings_tracker.py` reports per-campaign earnings.

## Stack

Python 3.10+ · ffmpeg · streamlink + yt-dlp (capture) · Kick/Twitch APIs ·
Flask (web dashboard) · YouTube Data API v3 (optional upload) ·
Anthropic API (optional AI titles — falls back to heuristics)

## Quick start

```bash
pip install -r requirements.txt
# install ffmpeg and make sure it's on PATH

# set up your streamer list
cp campaigns.example.json campaigns.json   # then edit it

python main.py --streamer <kick_slug>      # single-streamer mode
python watchlist_daemon.py                 # or: monitor everyone in campaigns.json
```

Clips appear in `./clips/` as `*_raw.mp4` (capture) and `*_reel.mp4` (final 9:16).

Useful commands:

```bash
python main.py --chat-test --streamer xqc   # watch chat stats without clipping
python check_live.py                        # who on the watchlist is live right now
python web_dashboard.py                     # browser dashboard for the clip queue
python earnings_tracker.py                  # earnings summary across campaigns
```

## Detection tuning

The thresholds live in `config.py` and matter more than anything else:

```python
"viewer_spike_threshold": 1.15,   # 15% jump over rolling average = spike
"chat_velocity_threshold": 8.0,   # msg/s that counts as chaos
"clip_cooldown_seconds": 120,     # don't take 20 clips of one fight
```

Every chat has a different baseline — the z-score handles most of that, but the
thresholds still need a first-day eyeball per streamer.

## YouTube upload (optional)

1. Google Cloud Console → enable **YouTube Data API v3** → create an OAuth
   **Desktop app** client → download as `client_secrets.json` in this folder.
2. `python main.py --auth-youtube` (one-time browser auth).
3. Set `"youtube_upload_enabled": True` in `config.py`.

`client_secrets.json`, tokens, `.env`, and your real `campaigns.json` are all
gitignored — nothing secret belongs in this repo.
