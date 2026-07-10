"""
config.py — Edit this file to configure the stream clipper.

The watchlist is driven exclusively by campaigns.json — add streamers there,
not here. No streamer names or channel slugs belong in this file.

Secrets (ANTHROPIC_API_KEY) live in a local .env file, loaded below. config.py
is imported by every entry point, so the key is available everywhere.
"""

from pathlib import Path as _Path

# Load secrets from .env (ANTHROPIC_API_KEY for AI-written hooks/titles/captions).
# Falls back silently to heuristics if the key or library is absent.
try:
    from dotenv import load_dotenv
    load_dotenv(_Path(__file__).parent / ".env")
except Exception:
    pass

CONFIG = {
    # ─── Daemon ───────────────────────────────────────────────────────────────
    "poll_interval_seconds":    90,
    "max_concurrent_monitors":  3,

    # Show alert in dashboard if no campaign added/modified in this many hours.
    "campaign_check_reminder_hours": 24,

    # ─── Spike Detection — Three-Tier System ──────────────────────────────────
    # Combined score = (chat_z × 0.50) + (audio_z × 0.30) + (viewer_signal × 0.20)
    # Tier 1: combined ≥ 2.5 → top ~1%, max queue priority
    # Tier 2: combined ≥ 1.5 → top ~7%, normal priority
    # Tier 3: combined ≥ 1.0 → top ~16%, lowest priority (fills slow days)
    "hype_threshold_tier1":     2.5,
    "hype_threshold_tier2":     1.5,
    "hype_threshold_tier3":     1.0,

    # Combined score weights (sum to 1.0)
    "weight_chat_zscore":       0.50,
    "weight_audio_spike":       0.30,
    "weight_viewer_spike":      0.20,

    # Minimum absolute msg/s alongside Z-score (prevents single-message trigger in dead chat)
    "chat_min_velocity":        0.4,

    # Chat corroboration: a real clippable moment makes CHAT react. Audio spikes
    # (loud slot music, bonus jingles) and viewer noise can only AMPLIFY a
    # chat-confirmed moment — never trigger a clip on their own while chat is flat.
    # This kills AFK-with-loud-music false positives. A "clip it" keyword spam
    # counts as chat reacting, so it bypasses this gate.
    "require_chat_corroboration": True,
    "chat_corroboration_min_z":   0.8,   # chat must be ≥ this many σ above its baseline

    # Sustained-spike: a real moment keeps chat elevated for several seconds; a brief
    # emote/copypasta blip does not. Require chat to stay above the corroboration
    # floor this long before clipping — filters "nothing happened" blips. A "clip it"
    # keyword spam still bypasses.
    "require_sustained_spike":    True,
    "spike_sustain_seconds":      8,

    # Viewer spike threshold: fraction above rolling average (0.15 = 15%)
    "viewer_spike_threshold":   0.15,

    "spike_check_interval_seconds": 5,

    # Cooldown scaling by viewer count (prevents queue flooding)
    "cooldown_scale_with_viewers": True,
    "cooldown_small_stream":    60,     # < 500 viewers: 1 min (training)
    "cooldown_medium_stream":   120,    # 500-2K: 2 min (training)
    "cooldown_large_stream":    150,    # 2K-10K: 2.5 min (training)
    "cooldown_massive_stream":  180,    # 10K+: 3 min (training)

    # "clip it" hard trigger: N+ unique users in 10 seconds fires regardless of Z-score
    "clip_keyword_trigger_count": 3,
    "clip_keywords": ["clip", "clip it", "clipit", "clipped", "w clip"],

    # General hype words: if 5+ appear simultaneously, soften Z threshold by 15%
    "hype_keyword_softener_count": 5,
    "hype_keyword_softener_pct":   0.15,

    # Per-session clip cap. After this many clips, only Tier 1 breaks through.
    # Override per-campaign via max_clips_session in campaigns.json.
    "max_clips_per_session":    8,

    # ─── Learning loop ────────────────────────────────────────────────────────
    # Exploration: occasionally clip a just-below-threshold moment so the system can
    # observe how sub-threshold moments actually perform (uncensors the training data).
    "exploration_enabled":       True,
    "exploration_rate":          0.10,   # 10% of eligible sub-threshold moments
    "exploration_band":          0.4,    # only moments this far below tier-3 qualify
    # Hold exploration clips in the queue for manual review instead of auto-posting.
    # Protects a fresh channel's authority. Flip to False once the channel is established.
    "exploration_review_only":   True,

    # Per-streamer threshold controller. Dormant by construction: a streamer's factor
    # stays 1.0 (no effect) until it has enough YouTube data to be trusted. Computed by
    # performance_tracker -> streamer_tuning.json, read live by the detector.
    "streamer_tuning_enabled":   True,

    # ─── Clip Generation ──────────────────────────────────────────────────────
    "clip_seconds":             45,     # Rolling pre-buffer length
    "output_dir":               "./clips",

    # TikTok cut: aggressive hook trim for maximum completion rate
    "tiktok_cut_min_seconds":   20,
    "tiktok_cut_max_seconds":   35,
    "tiktok_hook_trim_max":     15,     # Max seconds to trim dead intro

    # Shorts cut: more context for better shelf life
    "shorts_cut_min_seconds":   40,
    "shorts_cut_max_seconds":   55,
    "shorts_lead_in_seconds":   7,      # Extra context before peak vs TikTok start

    # Subtitles: OFF for now. faster-whisper mis-transcribes loud stream audio
    # (music/hype) into garbage captions. Re-enable once we have a cleaner setup.
    "subtitles_enabled":         False,

    # Quality gates
    "clip_min_duration_seconds": 15,
    "clip_max_duration_seconds": 60,
    "clip_min_hype_score":       1.0,   # Combined score minimum to queue
    "clip_dedupe_audio":         True,
    "audio_fingerprint_window":  5,     # Seconds of audio to hash for duplicate check

    # Hook text overlay: burned into first N seconds of tiktok_cut.mp4 only
    "hook_overlay_font":         "Impact",
    "hook_overlay_fontsize":     72,
    "hook_overlay_duration":     2.5,
    "hook_overlay_color":        "white",
    "hook_overlay_border_w":     4,
    "hook_overlay_border_color": "black",

    "cleanup_raw_after_clip":    True,
    "thumbnail_enabled":         True,

    # ─── Posting Schedule (AEST) ──────────────────────────────────────────────
    "dashboard_tiktok_slots":           ["10:00", "14:00", "19:00"],
    "dashboard_instagram_slots":        ["09:00"],
    "dashboard_instagram_unlock_date":  None,   # "YYYY-MM-DD" — set 3 weeks after account creation
    "dashboard_youtube_auto_time":      "05:00",  # AEST (2 PM EST)

    "alert_warning_minutes":     15,
    "missed_post_threshold_min": 30,

    # ─── YouTube ──────────────────────────────────────────────────────────────
    "youtube_upload_enabled":           True,
    # Manual-curation mode for launch. When False, the bot QUEUES every clip and
    # posts NOTHING automatically — you review them in the dashboard and hand-pick
    # the best to upload (recommended for the first 1-2 weeks on a fresh channel).
    # Flip to True once you trust it to auto-post within the window/daily-cap.
    "youtube_auto_upload":              False,
    # Dashboard marks clips whose content_category matches this as "on-niche" (post
    # these to keep the channel niche tight) vs "off-niche" (skip, or save for a 2nd
    # channel). Off-niche cards are dimmed so the OSRS clips stand out.
    "dashboard_primary_niche":          "osrs",
    "youtube_credentials_file":         "client_secrets.json",
    "youtube_privacy":                  "public",
    "youtube_category_id":              "20",
    "youtube_tags":                     ["kick", "clips", "gaming", "highlight",
                                         "livestream", "variety", "funny", "moments"],
    "youtube_made_for_kids":            False,
    # NEW-CHANNEL LAUNCH SETTING: 2/day. A fresh channel grows on consistency, not
    # volume — flooding a 0-sub channel makes most clips flop and trains the algorithm
    # that your content is low-engagement. Ramp: 2/day (wk 1-2) -> 3 (wk 3-4) -> 4-5 max.
    "youtube_daily_limit":              2,
    "youtube_min_gap_minutes":          90,    # spaces the 2 auto-posts within the window
    # Window is in the OPERATOR's local time (AEST). Set to hit US prime evening
    # (~7-11pm US Eastern), the largest English short-form audience: that maps to
    # ~09:00-13:00 AEST. Shifts ~1h with US daylight saving — not critical for Shorts.
    "youtube_post_window_start":        "09:00",
    "youtube_post_window_end":          "13:00",
    "youtube_min_reel_size_kb":         200,
    "youtube_osrs_credentials_file":     None,
    "youtube_gambling_credentials_file": None,

    # ─── Notifications ────────────────────────────────────────────────────────
    "notify_stream_live":           True,
    "notify_stream_offline":        True,
    "notify_new_clip_threshold":    7.5,   # Notify only for hype score ≥ this
    "notify_post_time":             True,
    "notify_earnings_milestones":   [10, 50, 100, 250, 500, 1000],  # USD
    "discord_webhook_url":          None,
}
