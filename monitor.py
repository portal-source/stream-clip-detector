"""
Stream Clipper - Auto-detects hype moments on Kick, clips 30s reels, uploads to YouTube.
"""

import os
import sys
import time
import json
import threading
import subprocess
import requests
import datetime
import re
import shutil
import tempfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from config import CONFIG

# streamlink may be installed as a module rather than a PATH command
_STREAMLINK_CMD = ["streamlink"] if shutil.which("streamlink") else [sys.executable, "-m", "streamlink"]

# ─── Optional imports ───────────────────────────────────────────────────────
try:
    import pysher
    HAS_PYSHER = True
except ImportError:
    HAS_PYSHER = False

# Cached Whisper model — loaded once on first clip, reused for all subsequent clips
_whisper_model = None

# Content category and extra hashtags come from campaigns.json
# (content_category + extra_hashtags fields) — no hardcoded streamer data here.
# The watchlist is built exclusively from active campaigns.

# Words/phrases that strongly signal something just happened.
# "clip" / "clip it" is the single strongest signal — viewers literally asking for a clip.
HYPE_KEYWORDS = frozenset([
    "clip", "clip it", "clipit", "letsgo", "lets go", "let's go",
    "omfg", "holy", "insane", "crazy", "no way", "pog", "poggers",
    "what", "rip", "gg", "lmao", "lmfao", "based", "legendary",
    "monka", "monkas", "widepeepo", "pepehands",
])


# ─── State ──────────────────────────────────────────────────────────────────

class StreamState:
    def __init__(self, streamer_name, platform):
        self.streamer_name = streamer_name
        self.platform = platform

        self.viewer_history = deque(maxlen=60)
        self.current_viewers = 0

        # Single deque of (timestamp, username, message) — keeps content + time together
        self.chat_messages = deque(maxlen=500)

        # EMA baseline for adaptive Z-score hype detection (self-calibrates per streamer)
        self._ema_vel = None    # initialised on first chat message
        self._ema_var = 1.0

        # Poisson burst baseline (chat_burst) — message rate EMA + observation count
        self._rate_ema = None     # baseline msgs/sec; frozen during bursts
        self._chat_checks = 0     # detector checks seen (warm-up gate)

        self.last_clip_time = 0
        self.clips_made = 0          # total clips this session (for session cap)
        self.lock = threading.Lock()
        self.last_chat_time = 0.0   # updated on every chat message — used by Pusher watchdog

        # Audio Z-score updated by AudioSpikeDetector every ~10 seconds
        # Read by SpikeDetector to form the combined score
        self.audio_z_score: float = 0.0

    def add_viewer_count(self, count):
        with self.lock:
            self.current_viewers = count
            self.viewer_history.append((time.time(), count))

    def add_chat_message(self, username, message):
        with self.lock:
            self.chat_messages.append((time.time(), username, message))
            self.last_chat_time = time.time()

    def chat_velocity(self, window_seconds=10):
        with self.lock:
            now = time.time()
            count = sum(1 for t, _, _ in self.chat_messages if now - t <= window_seconds)
            return count / window_seconds

    def caps_ratio(self, window_seconds=10):
        """Fraction of recent messages where ≥50% of letters are uppercase."""
        with self.lock:
            now = time.time()
            recent_msgs = [m for t, _, m in self.chat_messages if now - t <= window_seconds]
        if not recent_msgs:
            return 0.0
        def is_caps_heavy(msg):
            letters = [c for c in msg if c.isalpha()]
            return len(letters) >= 3 and sum(c.isupper() for c in letters) / len(letters) >= 0.6
        return sum(1 for m in recent_msgs if is_caps_heavy(m)) / len(recent_msgs)

    def unique_user_ratio(self, window_seconds=10):
        """Fraction of messages in window from distinct users. Low ratio = bot/spam."""
        with self.lock:
            now = time.time()
            recent = [(u, m) for t, u, m in self.chat_messages if now - t <= window_seconds]
        if not recent:
            return 1.0
        return len({u for u, _ in recent}) / len(recent)

    def chat_burst(self, window_seconds=10):
        """
        Poisson burst detection — the statistically correct significance test for chat
        (discrete events), and it self-scales from 50-viewer to 50k-viewer streams.
        The legacy EMA z-score's fixed 0.3-std floor made small-stream bursts
        mathematically unable to reach the clip threshold; this fixes that.

        Returns (z, ratio, k, uniq):
          z     — Poisson significance: (observed - expected) / sqrt(expected)
          ratio — observed / expected (burst multiplier vs baseline)
          k     — messages in the window
          uniq  — distinct chatters in the window
        The baseline rate is an EMA that FREEZES during bursts (ratio >= 1.5) so a
        spike can't inflate its own baseline and suppress itself.
        """
        with self.lock:
            now = time.time()
            recent = [(t, u) for t, u, _ in self.chat_messages if now - t <= window_seconds]
        k = len(recent)
        uniq = len({u for _, u in recent})
        vel = k / window_seconds

        if self._rate_ema is None:
            self._rate_ema = max(vel, 0.02)
        lam = max(self._rate_ema * window_seconds, 0.5)   # expected msgs this window
        ratio = k / lam
        if ratio < 1.5:   # quiet period — safe to learn the baseline
            self._rate_ema = 0.05 * vel + 0.95 * self._rate_ema
        self._chat_checks += 1

        z = (k - lam) / (lam ** 0.5)
        return z, ratio, k, uniq

    def chat_z_score(self, window_seconds=10):
        """Legacy EMA z-score (kept for excitement_score); detection now uses chat_burst."""
        vel = self.chat_velocity(window_seconds)
        alpha = 0.05
        if self._ema_vel is None:
            self._ema_vel = vel
        self._ema_vel = alpha * vel + (1 - alpha) * self._ema_vel
        diff = vel - self._ema_vel
        self._ema_var = alpha * diff ** 2 + (1 - alpha) * self._ema_var
        std = max(self._ema_var ** 0.5, 0.3)
        return (vel - self._ema_vel) / std

    def excitement_score(self, window_seconds=10):
        """Combined hype score: velocity × caps boost, gated by Z-score vs baseline."""
        vel = self.chat_velocity(window_seconds)
        caps = self.caps_ratio(window_seconds)
        z = self.chat_z_score(window_seconds)
        # Caps-heavy chat can boost up to 2×; Z-score below -1 suppresses false triggers
        z_factor = max(0.5, min(z / 2.0 + 1.0, 2.0))
        return vel * (1.0 + caps) * z_factor

    def viewer_spike_ratio(self, lookback_samples=10):
        with self.lock:
            if len(self.viewer_history) < lookback_samples + 1:
                return 1.0
            history = list(self.viewer_history)
            baseline = [v for _, v in history[-lookback_samples - 1:-1]]
            avg = sum(baseline) / len(baseline) if baseline else 1
            if avg == 0:
                return 1.0
            return self.current_viewers / avg

    def dynamic_cooldown(self) -> int:
        """Scale cooldown by viewer count: small streams clip more often, huge streams are selective."""
        if not CONFIG.get("cooldown_scale_with_viewers", True):
            return CONFIG.get("cooldown_medium_stream", 300)
        v = self.current_viewers
        if v < 500:
            return CONFIG.get("cooldown_small_stream", 180)
        elif v < 2000:
            return CONFIG.get("cooldown_medium_stream", 300)
        elif v < 10000:
            return CONFIG.get("cooldown_large_stream", 450)
        else:
            return CONFIG.get("cooldown_massive_stream", 750)

    def is_on_cooldown(self):
        return (time.time() - self.last_clip_time) < self.dynamic_cooldown()

    def mark_clip_taken(self):
        self.last_clip_time = time.time()
        self.clips_made += 1

    def get_recent_chat_snapshot(self):
        with self.lock:
            return [f"{u}: {m}" for _, u, m in self.chat_messages][-30:]


# ─── Kick ───────────────────────────────────────────────────────────────────

class KickMonitor:
    """
    Kick API is protected by Cloudflare and blocks server-side requests.

    Viewer count: polled via the public API with a browser User-Agent.
    Chat: connected via Kick's Pusher WebSocket (app key is publicly documented
    and used by multiple open source Kick chat bots/libraries).

    Pusher key: eb1d5f283081a78b932c  cluster: us2
    Channel format: chatrooms.{chatroom_id}.v2
    Event: App.Events.ChatMessageEvent
    """

    PUSHER_KEY = "32cbd69e4b950bf97679"   # updated June 2026 (old key eb1d5f... no longer valid)
    PUSHER_CLUSTER = "us2"

    def __init__(self, state: StreamState):
        self.state = state
        self.chatroom_id = None
        self._buffer = None      # RollingBuffer instance, started after stream URL is known
        self._buffer_started = False
        self._buffer_lock = threading.Lock()   # prevents race on double-start
        self._load_channel()

    def _load_channel(self):
        """
        Kick blocks most server-side requests via Cloudflare.
        Try to get the chatroom ID — needed for Pusher subscription.
        If this fails, chat monitoring won't work but viewer polling will still try.
        """
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
            "Referer": "https://kick.com",
        }
        try:
            r = requests.get(
                f"https://kick.com/api/v2/channels/{self.state.streamer_name}",
                headers=headers, timeout=15
            )
            if r.status_code == 200:
                data = r.json()
                self.chatroom_id = data.get("chatroom", {}).get("id")
                print(f"[Kick] Channel loaded. Chatroom ID: {self.chatroom_id}")
            elif r.status_code == 403:
                print(
                    "[Kick] ⚠️  Kick API returned 403 (Cloudflare block).\n"
                    "       This is common when running headlessly. Options:\n"
                    "       1. Set chatroom_id manually in config.py\n"
                    "          (find it by opening devtools on kick.com/{streamer})\n"
                    "       2. Run from a residential IP, not a VPN/server"
                )
                # Use manually-configured fallback if provided
                self.chatroom_id = CONFIG.get("kick_chatroom_id")
                if self.chatroom_id:
                    print(f"[Kick] Using manual chatroom_id from config: {self.chatroom_id}")
            else:
                print(f"[Kick] Unexpected status {r.status_code}")
        except Exception as e:
            print(f"[Kick] Channel load error: {e}")
            self.chatroom_id = CONFIG.get("kick_chatroom_id")

    def get_viewer_count(self):
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
        }
        r = requests.get(
            f"https://kick.com/api/v2/channels/{self.state.streamer_name}",
            headers=headers, timeout=15
        )
        if r.status_code == 200:
            data = r.json()
            livestream = data.get("livestream")
            if livestream:
                return livestream.get("viewer_count", 0)
        return None

    def poll_viewer_count(self, interval=30):
        print(f"[Kick] Polling viewer count every {interval}s")
        while True:
            try:
                count = self.get_viewer_count()
                if count is not None:
                    self.state.add_viewer_count(count)
                    print(f"[Kick] Viewers: {count:,} | Chat/s: {self.state.chat_velocity():.1f}")
                    # Start pre-buffer as soon as we know the stream is live
                    if not self._buffer_started:
                        threading.Thread(target=self.ensure_buffer_running, daemon=True).start()
                else:
                    print("[Kick] Stream offline or API blocked.")
            except Exception as e:
                print(f"[Kick] Viewer poll error: {e}")
            time.sleep(interval)

    @classmethod
    def _scrape_pusher_key(cls):
        """Re-scrape kick.com to find the current Pusher app key (handles key rotation)."""
        try:
            r = requests.get(
                "https://kick.com",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                timeout=15
            )
            match = re.search(r'pusher["\s]*key["\s]*["\']([a-f0-9]{20})["\']', r.text)
            if match:
                new_key = match.group(1)
                if new_key != cls.PUSHER_KEY:
                    print(f"[Kick Chat] Pusher key updated: {cls.PUSHER_KEY} → {new_key}")
                    cls.PUSHER_KEY = new_key
                return new_key
        except Exception as e:
            print(f"[Kick Chat] Key scrape failed: {e}")
        return cls.PUSHER_KEY

    def connect_chat(self):
        """
        Connect to Kick chat via Pusher WebSocket with automatic reconnection.
        On error 4001/4004 (invalid key) re-scrapes kick.com for the current key.
        Requires pysher: pip install pysher
        """
        if not HAS_PYSHER:
            print("[Kick Chat] pysher not installed. Run: pip install pysher")
            return

        if not self.chatroom_id:
            print("[Kick Chat] No chatroom ID — cannot connect.")
            return

        attempt = 0
        while True:
            attempt += 1
            try:
                self._connect_chat_once()
            except KeyboardInterrupt:
                return
            except Exception as e:
                print(f"[Kick Chat] Connection error: {e}")

            delay = min(2 ** min(attempt, 6), 60)
            print(f"[Kick Chat] Reconnecting in {delay}s (attempt {attempt})...")
            time.sleep(delay)

    def _connect_chat_once(self):
        state = self.state
        _invalid_key = threading.Event()
        _disconnect = threading.Event()   # set by watchdog or error handler to force reconnect

        def on_message(data):
            try:
                payload = json.loads(data)
                sender = payload.get("sender", {}).get("username", "?")
                content = payload.get("content", "")
                content = re.sub(r'\[emote:\d+:[^\]]*\]', '', content).strip()
                if not content:
                    content = "[emotes]"
                state.add_chat_message(sender, content)
            except Exception:
                pass

        def on_connect(data):
            channel_name = f"chatrooms.{self.chatroom_id}.v2"
            ch = pusher_client.subscribe(channel_name)
            ch.bind("App\\Events\\ChatMessageEvent", on_message)
            print(f"[Kick Chat] Subscribed to {channel_name}")

        def on_error(data):
            try:
                code = json.loads(data).get("code", 0) if isinstance(data, str) else 0
            except Exception:
                code = 0
            if code in (4001, 4004):
                print(f"[Kick Chat] Pusher error {code} — refreshing app key...")
                self._scrape_pusher_key()
                _invalid_key.set()
                _disconnect.set()

        def _watchdog():
            """Detects silent chat while stream is live and forces a reconnect."""
            while not _disconnect.wait(timeout=60):
                if state.current_viewers > 0 and state.last_chat_time > 0:
                    since = time.time() - state.last_chat_time
                    if since > 300:   # 5 min silence on a live stream = dropped connection
                        print(f"[Kick Chat] No messages for {int(since)}s — forcing reconnect")
                        _disconnect.set()

        print(f"[Kick Chat] Connecting to Pusher chatroom {self.chatroom_id}...")
        pusher_client = pysher.Pusher(
            key=self.PUSHER_KEY,
            cluster=self.PUSHER_CLUSTER,
            secure=True
        )
        pusher_client.connection.bind("pusher:connection_established", on_connect)
        pusher_client.connection.bind("pusher:error", on_error)
        pusher_client.connect()

        threading.Thread(target=_watchdog, daemon=True, name="pusher-watchdog").start()

        try:
            while True:
                if _disconnect.is_set():
                    pusher_client.disconnect()
                    return
                time.sleep(1)
        except KeyboardInterrupt:
            _disconnect.set()
            raise

    def _get_stream_url(self):
        """Resolve the direct HLS URL for the live stream."""
        url = f"https://kick.com/{self.state.streamer_name}"
        result = subprocess.run(
            _STREAMLINK_CMD + ["--stream-url", url, "best"],
            capture_output=True, text=True, timeout=20
        )
        stream_url = result.stdout.strip()
        if not stream_url or result.returncode != 0:
            return None
        return stream_url

    def ensure_buffer_running(self):
        """Start the rolling pre-buffer. Retries on transient stream URL failures."""
        with self._buffer_lock:
            if self._buffer is not None:
                return True         # already running
            if self._buffer_started:
                return False        # another thread is starting it — bail
            self._buffer_started = True  # claim the start under the lock

        print("[Kick] Resolving stream URL for pre-buffer...")
        stream_url = self._get_stream_url()
        if not stream_url:
            print("[Kick] Could not resolve stream URL — will retry next viewer poll.")
            with self._buffer_lock:
                self._buffer_started = False    # allow retry on next poll cycle
            return False

        buf = RollingBuffer(
            stream_url,
            clip_seconds=CONFIG.get("clip_seconds", 45),
            url_resolver=self._get_stream_url,   # lets the buffer re-resolve on stream restart
        )
        buf.start()
        with self._buffer_lock:
            self._buffer = buf
        print("[Kick] Pre-buffer warming up (waiting 20s for first segments)...")
        time.sleep(20)
        return True

    def capture_stream(self, slug):
        """
        Grab the last clip_seconds from the rolling pre-buffer.
        Falls back to live capture if the buffer isn't ready.
        """
        clip_seconds = CONFIG.get("clip_seconds", 45)
        out_path = Path(CONFIG["output_dir"]) / f"{slug}_raw.mp4"

        if self._buffer and self._buffer.grab_clip(str(out_path)):
            return str(out_path)

        # Fallback: capture forward from now (buffer not ready yet)
        print("[Kick] Buffer not ready — falling back to live capture...")
        stream_url = self._get_stream_url()
        if not stream_url:
            print("[Kick] Could not resolve stream URL.")
            return None
        try:
            subprocess.run([
                "ffmpeg", "-y", "-i", stream_url,
                "-t", str(clip_seconds), "-c", "copy", str(out_path)
            ], timeout=clip_seconds + 30, check=True,
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print(f"[Kick] Captured (live): {out_path}")
            return str(out_path)
        except Exception as e:
            print(f"[Kick] Capture failed: {e}")
            return None


# ─── Rolling Pre-Buffer ─────────────────────────────────────────────────────

class RollingBuffer:
    """
    Continuously records the live stream into a rolling temp file so we can
    save the PAST 30 seconds when a spike fires, not the NEXT 30 seconds.

    Strategy: ffmpeg writes a ~90-second segment file on repeat (segment muxer).
    When a clip is requested, we concatenate the two most recent segments and
    trim to the last `clip_seconds` seconds.
    """

    SEGMENT_DURATION = 15    # shorter segments = finer-grained clip accuracy
    KEEP_SEGMENTS = 8        # 8 × 15s = 120s rolling history (need ~90s, +2 for headroom)
    WRAP_AT = KEEP_SEGMENTS + 2  # segment_wrap: circular buffer reuses indices

    def __init__(self, stream_url, clip_seconds=30, url_resolver=None):
        self.stream_url = stream_url
        self.clip_seconds = clip_seconds
        self._url_resolver = url_resolver   # callable() → fresh HLS URL, for stream restarts
        self._tmpdir = tempfile.mkdtemp(prefix="stream_buf_")
        self._proc = None
        self._lock = threading.Lock()
        self._running = False

    def start(self):
        self._running = True
        t = threading.Thread(target=self._record_loop, daemon=True)
        t.start()
        history = self.SEGMENT_DURATION * self.KEEP_SEGMENTS
        print(f"[Buffer] Rolling pre-buffer started ({self.SEGMENT_DURATION}s segments × {self.KEEP_SEGMENTS} = {history}s history)")

    def stop(self):
        self._running = False
        if self._proc:
            try:
                self._proc.terminate()
            except Exception:
                pass
        try:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
        except Exception:
            pass

    def _record_loop(self):
        seg_pattern = os.path.join(self._tmpdir, "seg%03d.ts")
        while self._running:
            cmd = [
                "ffmpeg", "-y",
                "-i", self.stream_url,
                "-c", "copy",
                "-f", "segment",
                "-segment_time", str(self.SEGMENT_DURATION),
                "-segment_wrap", str(self.WRAP_AT),   # circular: reuses indices, prevents disk fill
                "-reset_timestamps", "1",
                seg_pattern
            ]
            try:
                self._proc = subprocess.Popen(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                self._proc.wait()
            except Exception as e:
                print(f"[Buffer] Record error: {e}")

            if not self._running:
                break

            # ffmpeg exited — stream likely went offline. Try to get a fresh URL.
            if self._url_resolver:
                print("[Buffer] Stream dropped — trying to re-resolve URL...")
                time.sleep(15)   # give the stream time to restart
                new_url = self._url_resolver()
                if new_url:
                    self.stream_url = new_url
                    print("[Buffer] Reconnected with fresh URL.")
                else:
                    print("[Buffer] Stream still offline — waiting 30s before retry.")
                    time.sleep(30)
            else:
                time.sleep(5)

    def _sorted_segments(self):
        """Return available segment files sorted by segment index (not mtime)."""
        segs = list(Path(self._tmpdir).glob("seg*.ts"))
        def seg_index(p):
            m = re.search(r'seg(\d+)', p.name)
            return int(m.group(1)) if m else 0
        return sorted(segs, key=seg_index)

    def grab_clip(self, out_path):
        """Extract the last `clip_seconds` from the circular buffer into out_path."""
        segs = self._sorted_segments()
        if not segs:
            print("[Buffer] No segments available yet.")
            return False

        # With circular indexing, the most-recently-written segment might not be the
        # highest-numbered. Sort by mtime to get write order, then take KEEP_SEGMENTS.
        segs_by_time = sorted(segs, key=lambda p: p.stat().st_mtime)
        use = segs_by_time[-self.KEEP_SEGMENTS:]

        concat_file = os.path.join(self._tmpdir, "concat.txt")
        with open(concat_file, "w") as f:
            for seg in use:
                # Forward slashes for ffmpeg on Windows
                f.write(f"file '{seg.as_posix()}'\n")

        # Measure total available duration
        probe = subprocess.run([
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            "-f", "concat", "-safe", "0",
            concat_file
        ], capture_output=True, text=True, timeout=15)

        try:
            total_dur = float(probe.stdout.strip())
        except ValueError:
            total_dur = self.SEGMENT_DURATION * len(use)

        seek = max(0, total_dur - self.clip_seconds)

        # -avoid_negative_ts make_zero: normalises DTS to start at 0, required for
        # YouTube to display the progress bar correctly after upload
        result = subprocess.run([
            "ffmpeg", "-y",
            "-f", "concat", "-safe", "0",
            "-i", concat_file,
            "-ss", str(seek),
            "-t", str(self.clip_seconds),
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            out_path
        ], capture_output=True, text=True, timeout=60)

        if result.returncode == 0 and os.path.exists(out_path):
            print(f"[Buffer] Clip extracted: last {self.clip_seconds}s → {out_path}")
            return True
        print(f"[Buffer] ffmpeg extract error:\n{result.stderr[-400:]}")
        return False


# ─── Spike Detector ─────────────────────────────────────────────────────────

class SpikeDetector:
    """
    Three-tier hype detection using a combined score:
      combined = (chat_z × 0.50) + (audio_z × 0.30) + (viewer_signal × 0.20)

    Tier 1 (≥ 2.5): top ~1% — max queue priority
    Tier 2 (≥ 1.5): top ~7% — normal priority
    Tier 3 (≥ 1.0): top ~16% — low priority, fills slow days

    After the session cap (max_clips_per_session), only Tier 1 breaks through.
    The campaign's max_clips_session overrides the config default.
    """

    def __init__(self, state: StreamState, pipeline, campaign: dict | None = None):
        self.state    = state
        self.pipeline = pipeline
        self._campaign = campaign or {}
        self._tuning = {}              # per-streamer threshold factors from the learning loop
        self._tuning_loaded = 0.0
        self._elevated_since = None    # when chat first crossed the corroboration floor

    @property
    def _session_cap(self) -> int:
        return (self._campaign.get("max_clips_session")
                or CONFIG.get("max_clips_per_session", 8))

    def _streamer_factor(self) -> float:
        """Per-streamer threshold multiplier from the learning loop (1.0 = no change).
        Refreshed from streamer_tuning.json every 5 min. Stays 1.0 for any streamer
        without enough trusted data, so this is a no-op until the data justifies it."""
        if not CONFIG.get("streamer_tuning_enabled", True):
            return 1.0
        now = time.time()
        if now - self._tuning_loaded > 300:
            try:
                p = Path(CONFIG.get("output_dir", "./clips")) / "streamer_tuning.json"
                self._tuning = json.loads(p.read_text()) if p.exists() else {}
            except Exception:
                self._tuning = {}
            self._tuning_loaded = now
        return float(self._tuning.get(self.state.streamer_name.lower(), 1.0))

    def _maybe_explore(self, combined: float, t3: float) -> bool:
        """Occasionally clip a just-below-threshold moment to uncensor the data —
        we never otherwise observe how sub-threshold moments would have performed."""
        if not CONFIG.get("exploration_enabled", True):
            return False
        band = CONFIG.get("exploration_band", 0.4)
        if not (t3 - band <= combined < t3):
            return False
        import random
        return random.random() < CONFIG.get("exploration_rate", 0.10)

    def run(self):
        print("[Detector] Spike detector running (3-tier)...")
        while True:
            time.sleep(CONFIG["spike_check_interval_seconds"])
            self._check()

    def _check(self):
        if self.state.is_on_cooldown():
            return

        caps         = self.state.caps_ratio()
        unique_ratio = self.state.unique_user_ratio()
        viewer_ratio = self.state.viewer_spike_ratio()
        audio_z      = self.state.audio_z_score

        # ── Chat burst (Poisson) — the primary signal ────────────────────────
        # Significance AND magnitude must both hold: statistically improbable
        # (z) and at least 1.5x the baseline rate, with enough distinct people
        # (>=3 uniq, >=5 msgs) that it isn't one spammer or tiny-sample noise.
        z, ratio, k_msgs, uniq = self.state.chat_burst()
        chat_term = min(max(z, 0.0), 5.0) if (ratio >= 1.5 and k_msgs >= 5 and uniq >= 3) else 0.0

        # Warm-up: need ~60s of baseline observation before z is meaningful.
        warm = self.state._chat_checks >= 12

        # ── Viewer signal: normalised so 15% spike → 1.0 ────────────────────
        vst = CONFIG.get("viewer_spike_threshold", 0.15)
        viewer_signal = max(0.0, (viewer_ratio - 1.0) / vst) if vst > 0 else 0.0

        # ── Combined score ───────────────────────────────────────────────────
        w_chat  = CONFIG.get("weight_chat_zscore", 0.50)
        w_audio = CONFIG.get("weight_audio_spike",  0.30)
        w_view  = CONFIG.get("weight_viewer_spike",  0.20)
        combined = chat_term * w_chat + audio_z * w_audio + viewer_signal * w_view

        # ── Once-a-minute diagnostic so "why isn't it clipping?" is visible ──
        self._diag = getattr(self, "_diag", 0) + 1
        if self._diag % 12 == 0:
            print(f"[Detector] {self.state.streamer_name}: "
                  f"chat {k_msgs} msgs/10s ({uniq} users, {ratio:.1f}x baseline, z={z:.1f}) "
                  f"| audio z={audio_z:.1f} | combined {combined:.2f} "
                  f"(need {CONFIG.get('hype_threshold_tier3', 1.0):.1f})"
                  f"{'' if warm else ' | warming up'}")

        # Suppress when mostly bot/spam messages
        if combined >= CONFIG.get("hype_threshold_tier3", 1.0) and unique_ratio < 0.25:
            combined *= 0.5

        # ── Keyword analysis ─────────────────────────────────────────────────
        with self.state.lock:
            _now    = time.time()
            _recent = [m.lower() for t, _, m in self.state.chat_messages if _now - t <= 10]

        clip_keywords  = CONFIG.get("clip_keywords", ["clip", "clip it", "clipit", "clipped"])
        clip_requests  = sum(
            1 for m in _recent
            if any(kw == m.strip() or m.startswith(kw + " ") or f" {kw}" in m
                   for kw in clip_keywords)
        )
        clip_trigger = clip_requests >= CONFIG.get("clip_keyword_trigger_count", 3)

        # Hype keyword softener: if 5+ fire, boost combined by the softener percentage
        hype_hits = sum(1 for m in _recent if any(kw in m for kw in HYPE_KEYWORDS))
        softener_count = CONFIG.get("hype_keyword_softener_count", 5)
        softener_pct   = CONFIG.get("hype_keyword_softener_pct", 0.15)
        if hype_hits >= softener_count:
            combined += combined * softener_pct

        # Warm-up gate: don't fire on a half-learned baseline ("clip it" spam bypasses)
        if not warm and not clip_trigger:
            return

        # Quiet gate: no chat burst, no strong audio/viewer signal, no keyword spam
        if chat_term == 0.0 and audio_z < 1.0 and viewer_signal < 1.0 and not clip_trigger:
            return

        # Track how long chat has been continuously elevated (sustained run vs blip).
        floor = CONFIG.get("chat_corroboration_min_z", 0.8)
        if chat_term >= floor:
            if self._elevated_since is None:
                self._elevated_since = time.time()
        else:
            self._elevated_since = None

        # Chat corroboration gate: chat must actually be reacting, and the reaction
        # must SUSTAIN — audio/viewer spikes alone (loud music) or a 2-second emote
        # blip ("nothing happened") must not clip. "clip it" keyword spam bypasses.
        if CONFIG.get("require_chat_corroboration", True) and not clip_trigger:
            if chat_term < floor:
                return  # chat is flat — not a real moment, no matter how loud
            if CONFIG.get("require_sustained_spike", True):
                elev = (time.time() - self._elevated_since) if self._elevated_since else 0
                if elev < CONFIG.get("spike_sustain_seconds", 8):
                    return  # spike too brief — likely an emote blip, not a real moment

        # ── Tier assignment ──────────────────────────────────────────────────
        t1 = CONFIG.get("hype_threshold_tier1", 2.5)
        t2 = CONFIG.get("hype_threshold_tier2", 1.5)
        t3 = CONFIG.get("hype_threshold_tier3", 1.0)

        # Per-streamer controller scales the "should we clip at all" thresholds.
        # factor < 1 → clip more (proven streamer); > 1 → clip less. The elite T1 bar
        # is left fixed so the cap-bypass tier isn't loosened.
        factor = self._streamer_factor()
        t2 *= factor
        t3 *= factor

        exploration = False
        if combined >= t1:
            tier = 1
        elif combined >= t2:
            tier = 2
        elif combined >= t3 or clip_trigger:
            tier = 3
        elif self._maybe_explore(combined, t3):
            tier = 3
            exploration = True
        else:
            return  # below all thresholds

        # ── Session cap: after cap, only Tier 1 passes ──────────────────────
        cap = self._session_cap
        if self.state.clips_made >= cap and tier > 1:
            return  # cap reached, non-Tier-1 suppressed

        # ── Build hype score (0–10 for queue priority) ───────────────────────
        hype_score = round(
            chat_term * 0.5 +
            min(audio_z, 3.0) * 0.3 +
            min(viewer_signal, 3.0) * 0.2 +
            min(clip_requests, 5) * 0.3 +
            caps * 1.0,
            2
        )

        # ── Build reason list ────────────────────────────────────────────────
        reasons = []
        if chat_term > 0:
            caps_note = f" {caps*100:.0f}% caps" if caps > 0.3 else ""
            reasons.append(f"chat {ratio:.1f}x ({k_msgs} msgs/{uniq} users){caps_note}")
        if audio_z >= 1.0:
            reasons.append(f"audio z={audio_z:.1f}")
        if viewer_signal >= 1.0:
            reasons.append(f"viewer +{(viewer_ratio-1)*100:.0f}%")
        if clip_requests > 0:
            reasons.append(f"{clip_requests}× CLIP")

        if exploration:
            reasons = reasons + ["exploration"]
        tier_label = f"T{tier}" + (" [EXPLORE]" if exploration else "")
        print(f"\n[HYPE] {tier_label} — combined {combined:.2f} — score {hype_score:.1f}"
              f" | {' + '.join(reasons)} | {self.state.current_viewers:,} viewers"
              f" | session {self.state.clips_made}/{cap}")
        self.state.mark_clip_taken()
        self.pipeline.trigger_clip(reasons, hype_score, hype_tier=tier, exploration=exploration)


# ─── Audio Spike Detector ────────────────────────────────────────────────────

class AudioSpikeDetector:
    """
    Reads audio RMS level from rolling buffer segments every ~10 seconds.
    Maintains a rolling baseline (60 samples = ~10 min) and computes a Z-score
    that the SpikeDetector folds into the combined hype score.

    Uses the buffer's tmpdir rather than opening a separate stream connection,
    so it adds zero additional network overhead.
    """

    SAMPLE_INTERVAL = 10      # seconds between measurements
    HISTORY_SAMPLES = 60      # rolling window depth (~10 minutes)

    def __init__(self, state: StreamState, buffer_getter):
        """
        state         — shared StreamState (audio_z_score is written here)
        buffer_getter — callable() → RollingBuffer | None  (gets current buffer)
        """
        self._state    = state
        self._get_buf  = buffer_getter
        self._history: deque[float] = deque(maxlen=self.HISTORY_SAMPLES)
        self._ema_rms  = None
        self._ema_var  = 1.0
        self._running  = False

    def start(self):
        self._running = True
        threading.Thread(target=self._loop, daemon=True,
                         name=f"{self._state.streamer_name}-audio").start()

    def stop(self):
        self._running = False

    def _loop(self):
        while self._running:
            time.sleep(self.SAMPLE_INTERVAL)
            if not self._running:
                break
            rms = self._sample_rms()
            if rms is not None:
                self._update(rms)

    def _sample_rms(self) -> float | None:
        """
        Pick the most-recently-written segment from the buffer and measure
        audio RMS using ffmpeg astats. Returns dB value, or None on failure.
        """
        buf = self._get_buf()
        if buf is None:
            return None
        try:
            tmpdir = getattr(buf, "_tmpdir", None)
            if not tmpdir:
                return None
            segs = sorted(Path(tmpdir).glob("seg*.ts"),
                          key=lambda p: p.stat().st_mtime)
            if not segs:
                return None
            latest = segs[-1]
            result = subprocess.run([
                "ffmpeg", "-i", str(latest),
                "-t", "3",
                "-af", "astats=metadata=1:reset=1",
                "-f", "null", "-"
            ], capture_output=True, text=True, timeout=10)
            # Parse "RMS level dB: -XX.XX" from astats stderr
            for line in result.stderr.splitlines():
                if "RMS level dB:" in line:
                    try:
                        val = float(line.split(":")[-1].strip())
                        if val > -100:       # -100 dB = silence / no audio
                            return val
                    except ValueError:
                        pass
        except Exception:
            pass
        return None

    def _update(self, rms_db: float):
        """Update rolling Z-score baseline and write to state.audio_z_score."""
        alpha = 0.05
        if self._ema_rms is None:
            self._ema_rms = rms_db
        self._ema_rms = alpha * rms_db + (1 - alpha) * self._ema_rms
        diff = rms_db - self._ema_rms
        self._ema_var = alpha * diff ** 2 + (1 - alpha) * self._ema_var
        std = max(self._ema_var ** 0.5, 1.0)   # floor at 1 dB
        z = (rms_db - self._ema_rms) / std
        self._state.audio_z_score = max(0.0, z)   # only positive spikes matter


# ─── Clip + Reel Pipeline ───────────────────────────────────────────────────

class ClipPipeline:
    def __init__(self, state: StreamState, twitch_monitor=None, kick_monitor=None):
        self.state = state
        self.twitch = twitch_monitor
        self.kick = kick_monitor
        self.output_dir = Path(CONFIG["output_dir"])
        self.output_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _sanitize(text, max_len=55):
        """Strip characters that break ffmpeg drawtext, plus non-ASCII. Emoji can't
        be painted by drawtext (they render as tofu boxes), so they're removed from
        burned-in text here — the YouTube title/description keep them (set elsewhere)."""
        text = str(text)[:max_len]
        for ch in ["'", "’", '"', ":", "\\", "[", "]", "=", "%", "\n", "\r", ",", "@"]:
            text = text.replace(ch, "")
        text = text.encode("ascii", "ignore").decode()   # drop emoji / non-ASCII
        return " ".join(text.split()).strip()             # collapse leftover gaps

    def trigger_clip(self, reasons: list, hype_score: float = 0.0, hype_tier: int = 2,
                     exploration: bool = False):
        t = threading.Thread(
            target=self._run_pipeline,
            args=(reasons, hype_score, hype_tier, exploration), daemon=True
        )
        t.start()

    def _run_pipeline(self, reasons: list, hype_score: float = 0.0, hype_tier: int = 2,
                      exploration: bool = False):
        clip_trigger_time = time.time()
        timestamp  = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        slug       = f"{self.state.streamer_name}_{timestamp}"
        streamer   = self.state.streamer_name

        from campaign_tracker import best_campaign_for_streamer
        _campaign  = best_campaign_for_streamer(streamer.lower())
        game_tag   = (_campaign.get("content_category") if _campaign else None) or "gaming"
        extra_tags = (_campaign.get("extra_hashtags") or []) if _campaign else []
        chat_snapshot = self.state.get_recent_chat_snapshot()

        print(f"\n[Pipeline] T{hype_tier} — {slug}  (hype {hype_score:.1f})")

        # ── Quality gate 1: hype score (config floor, raised by your ratings) ─
        # A streamer with 10+ of your ratings gets their own learned bar (their chat
        # may run hotter/colder than average); everyone else uses the global bar.
        min_hype = CONFIG.get("clip_min_hype_score", 1.0)
        bar_src = "config"
        try:
            lt_path = Path(CONFIG.get("output_dir", "./clips")) / "learned_threshold.json"
            if lt_path.exists():
                lt = json.loads(lt_path.read_text())
                learned = (lt.get("per_streamer") or {}).get(streamer.lower())
                if learned:
                    bar_src = "your ratings of " + streamer
                else:
                    learned = lt.get("min_hype_score")
                    if learned:
                        bar_src = "your ratings"
                if learned:
                    min_hype = max(min_hype, float(learned))
        except Exception:
            pass
        if hype_score < min_hype:
            print(f"[Pipeline] Skipping — hype {hype_score:.1f} < {min_hype:.1f} (bar from {bar_src})")
            return

        title, tiktok_caption, instagram_caption, hook_text, clip_tags, moment_type = \
            self._generate_ai_content(chat_snapshot, reasons, game_tag)

        raw_path = self._get_clip(slug)
        if not raw_path:
            print("[Pipeline] Clip grab failed.")
            return

        # ── Quality gate 2: audio fingerprint (duplicate detection) ──────────
        if CONFIG.get("clip_dedupe_audio", True):
            if self._is_duplicate(raw_path, slug):
                print("[Pipeline] Skipping — duplicate moment.")
                try: os.remove(raw_path)
                except Exception: pass
                return

        clip_duration = CONFIG.get("clip_seconds", 45)
        hook_offset   = self._find_hook_offset(clip_trigger_time, clip_duration)
        silence_end   = self._find_silence_end(raw_path)

        # Cap the hook trim by the ACTUAL raw length — the buffer may not hold a full
        # clip_seconds yet (e.g. right after the stream connects). Without this, a 15s
        # trim into a 16s clip leaves a 0.7s cut. Keep >= tiktok_cut_min_seconds.
        raw_dur = self._get_reel_duration(raw_path)
        if raw_dur > 0:
            max_off = max(0.0, raw_dur - CONFIG.get("tiktok_cut_min_seconds", 20))
            hook_offset = min(hook_offset, max_off)

        # Transcribe once, share between both cuts
        subtitle_segments = self._transcribe_clip(raw_path, slug)

        # ── TikTok cut (20–35s): hook-trimmed, tight silence trim ───────────
        tiktok_path = self._build_tiktok_cut(
            raw_path, slug, title, subtitle_segments,
            hook_offset=hook_offset, silence_end=silence_end
        )

        # ── Shorts cut (40–55s): more context before peak, no hook overlay ───
        shorts_path = self._build_shorts_cut(
            raw_path, slug, title, subtitle_segments,
            hook_offset=hook_offset, silence_end=silence_end
        )

        # Raw clip no longer needed
        if CONFIG.get("cleanup_raw_after_clip", True):
            try: os.remove(raw_path)
            except Exception: pass

        if not tiktok_path:
            print("[Pipeline] TikTok cut failed — aborting.")
            if shorts_path:
                try: os.remove(shorts_path)
                except Exception: pass
            return

        # ── Quality gate 3: TikTok cut duration ─────────────────────────────
        tiktok_dur = self._get_reel_duration(tiktok_path)
        min_dur    = CONFIG.get("clip_min_duration_seconds", 15)
        max_dur    = CONFIG.get("clip_max_duration_seconds", 60)
        if tiktok_dur < min_dur or tiktok_dur > max_dur:
            print(f"[Pipeline] Skipping — TikTok cut {tiktok_dur:.1f}s outside [{min_dur}–{max_dur}s]")
            for p in [tiktok_path, shorts_path]:
                if p:
                    try: os.remove(p)
                    except Exception: pass
            return

        shorts_dur = self._get_reel_duration(shorts_path) if shorts_path else 0.0
        if shorts_path and (shorts_dur < min_dur or shorts_dur > 60):
            print(f"[Pipeline] Shorts cut {shorts_dur:.1f}s out of range — discarding")
            try: os.remove(shorts_path)
            except Exception: pass
            shorts_path = None
            shorts_dur = 0.0

        print(f"[Pipeline] TikTok cut: {tiktok_dur:.1f}s | Shorts cut: {shorts_dur:.1f}s")

        # ── Hook text overlay: burned into first 2.5s of TikTok cut only ─────
        hook_applied = False
        if hook_text and tiktok_path:
            tiktok_path, hook_applied = self._apply_hook_overlay(tiktok_path, hook_text, slug)

        # ── Thumbnail from TikTok cut frame 3 ───────────────────────────────
        thumb_path = None
        if CONFIG.get("thumbnail_enabled", True):
            thumb_path = self._generate_thumbnail(tiktok_path, title, slug)

        # ── Build hashtag stack ──────────────────────────────────────────────
        streamer_tag = f"#{streamer.replace(' ', '')}"
        if game_tag == "osrs":
            base_tags = ["#OSRS", "#OldSchoolRuneScape", "#RuneScape",
                         "#OSRSClips", "#Gaming", "#Kick", "#2007scape"]
        elif game_tag == "gambling":
            base_tags = ["#Kick", "#Slots", "#Casino", "#Gambling",
                         "#KickClips", "#Gaming", "#BigWin"]
        else:
            base_tags = ["#Kick", "#Gaming", "#KickClips",
                         "#Funny", "#LiveStream", "#React"]
        seen = {t.lower() for t in base_tags}
        for tag in [streamer_tag] + extra_tags:
            if tag.lower() not in seen and len(base_tags) < 15:
                base_tags.append(tag); seen.add(tag.lower())
        for tag in clip_tags:
            if len(base_tags) >= 15: break
            if tag.lower() not in seen:
                base_tags.append(tag); seen.add(tag.lower())

        yt_description = (
            f"{streamer.upper()} on Kick 🔥💰\n\n"
            f"🔔 Subscribe for daily clips\n\n"
            f"{' '.join(base_tags)}"
        )

        # ── Write to posting queue ───────────────────────────────────────────
        # Returns the final queue-dir paths (files have been moved there)
        queue_tiktok, queue_shorts, queue_thumb = self._write_queue_entry(
            slug               = slug,
            tiktok_path        = tiktok_path,
            shorts_path        = shorts_path,
            thumb_path         = thumb_path,
            title              = title,
            tiktok_caption     = tiktok_caption,
            instagram_caption  = instagram_caption,
            hook_text_overlay  = hook_text,
            hook_overlay_applied = hook_applied,
            hashtags           = base_tags,
            hype_score         = hype_score,
            hype_tier          = hype_tier,
            hype_reasons       = reasons,
            tiktok_dur         = tiktok_dur,
            shorts_dur         = shorts_dur,
            subtitle_burned    = bool(subtitle_segments),
            game_tag           = game_tag,
            moment_type        = moment_type,
            exploration        = exploration,
            campaign           = _campaign,
        )

        # ── YouTube: auto-upload, or queue for manual curation ───────────────
        # Manual-curation mode (youtube_auto_upload=False): the bot queues every clip
        # and the operator hand-picks the best to post from the dashboard. Exploration
        # clips are always held regardless of mode.
        auto_upload     = CONFIG.get("youtube_auto_upload", True)
        hold_for_review = exploration and CONFIG.get("exploration_review_only", True)
        if CONFIG.get("youtube_upload_enabled") and queue_tiktok and auto_upload and not hold_for_review:
            upload_path = queue_shorts or queue_tiktok
            if upload_path and os.path.exists(upload_path):
                from youtube_uploader import upload_to_youtube
                yt_url = upload_to_youtube(upload_path, title, yt_description,
                                           game_tag=game_tag, thumb_path=queue_thumb)
                self._record_youtube_result(slug, yt_url)
        elif not auto_upload:
            print(f"[Pipeline] Queued for manual review (auto-upload off): {slug}")
        elif hold_for_review:
            print(f"[Pipeline] Exploration clip held for review: {slug}")

    def _record_youtube_result(self, slug: str, yt_url):
        """Record the auto-upload outcome in the queued clip's post_data.json so the
        dashboard shows the true state (posted / queued) and never double-uploads."""
        pd_path = Path(CONFIG.get("output_dir", "./clips")) / "queue" / slug / "post_data.json"
        if not pd_path.exists():
            return
        try:
            with open(pd_path, encoding="utf-8") as f:
                data = json.load(f)
            yt = data.setdefault("post_status", {}).setdefault("youtube", {})
            if yt_url and yt_url not in ("MISSING", "TOO_SMALL"):
                yt.update({"status": "posted",
                           "posted_at": datetime.datetime.now().isoformat(),
                           "post_url": yt_url})
                print(f"[Pipeline] YouTube uploaded: {yt_url}")
            else:
                # None → rate-limited/queued for the worker; sentinel → permanently skipped
                yt["status"] = "queued" if yt_url is None else "skipped"
            with open(pd_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            print(f"[Pipeline] Could not record YouTube status: {e}")

    def _get_clip(self, slug):
        if self.kick:
            return self.kick.capture_stream(slug)
        return None

    def _build_reel(self, raw_path, slug, title, subtitle_segments=None,
                    hook_offset=0, silence_end=None):
        """
        Build 9:16 vertical reel: dark top band (AI title + streamer) + letterboxed video
        + faster-whisper subtitles burned in TikTok style. No chat overlay.

        hook_offset: seconds to seek into raw_path before encoding (trim dead intro)
        silence_end: trim output to this many seconds (trims trailing silence)
        """
        out_path = str(self.output_dir / f"{slug}_reel.mp4")
        ass_path = str(self.output_dir / f"{slug}_subs.ass")
        streamer = self.state.streamer_name.upper()
        san = self._sanitize   # shorthand

        def wrap_title(raw, max_chars=24):
            raw = san(raw, max_len=50)
            if len(raw) <= max_chars:
                return raw, ""
            idx = raw.rfind(" ", 0, max_chars + 1)
            if idx == -1:
                idx = max_chars
            return raw[:idx].strip(), raw[idx:].strip()[:max_chars]

        if not title:
            title = f"{streamer} GOES OFF"
        title_l1, title_l2 = wrap_title(title)

        v = self.state.current_viewers
        viewers_str = f"{v // 1000}K" if v >= 1000 else str(v)

        filters = [
            "drawbox=x=0:y=0:w=iw:h=250:color=black:t=9999",
            f"drawtext=text='{title_l1}':font=Impact:fontsize=58:fontcolor=0xFFD700"
            f":shadowcolor=black:shadowx=2:shadowy=2:x=(w-text_w)/2:y=22",
        ]
        if title_l2:
            filters.append(
                f"drawtext=text='{title_l2}':font=Impact:fontsize=58:fontcolor=0xFFD700"
                f":shadowcolor=black:shadowx=2:shadowy=2:x=(w-text_w)/2:y=88"
            )
            streamer_y = 152
        else:
            streamer_y = 90

        filters += [
            f"drawtext=text='{san(streamer)}':fontsize=28:fontcolor=white"
            f":shadowcolor=black:shadowx=1:shadowy=1:x=(w-text_w)/2:y={streamer_y}",
            f"drawtext=text='{viewers_str} VIEWERS':fontsize=22:fontcolor=0x00FF88"
            f":shadowcolor=black:shadowx=1:shadowy=1:x=(w-text_w)/2:y={streamer_y+40}",
        ]

        has_subs = subtitle_segments and self._write_ass(subtitle_segments, ass_path)
        if has_subs:
            ass_ffmpeg = ass_path.replace("\\", "/")
            if len(ass_ffmpeg) >= 2 and ass_ffmpeg[1] == ":":
                ass_ffmpeg = ass_ffmpeg[0] + "\\:" + ass_ffmpeg[2:]
            filters.append(f"subtitles='{ass_ffmpeg}'")

        vf = "scale=1080:-2,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black," + ",".join(filters)

        # Build ffmpeg command — hook_offset seeks past dead intro, silence_end trims tail
        cmd = ["ffmpeg", "-y"]
        if hook_offset > 0:
            cmd += ["-ss", f"{hook_offset:.2f}"]
            print(f"[Pipeline] Hook trim: starting at {hook_offset:.1f}s into clip")
        cmd += ["-i", raw_path]
        if silence_end is not None:
            # silence_end is relative to original clip; adjust for hook seek
            adjusted_end = max(15.0, silence_end - hook_offset)
            cmd += ["-t", f"{adjusted_end:.2f}"]
            print(f"[Pipeline] Silence trim: cutting at {silence_end:.1f}s")
        cmd += [
            "-vf", vf,
            "-c:v", "libx264", "-preset", "fast", "-crf", "22",
            "-c:a", "aac", "-b:a", "128k",
            out_path,
        ]

        print(f"[Pipeline] VF ({len(vf)} chars): {vf[:220]}...")
        print("[Pipeline] Building reel with ffmpeg...")
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            if result.returncode == 0 and os.path.exists(out_path):
                size_mb = os.path.getsize(out_path) / 1024 / 1024
                print(f"[Pipeline] Reel built: {out_path} ({size_mb:.1f} MB)")
                return out_path
            print(f"[Pipeline] ffmpeg stderr:\n{result.stderr[-2500:]}")
            return None
        except subprocess.TimeoutExpired:
            print("[Pipeline] ffmpeg timed out.")
            return None
        except Exception as e:
            print(f"[Pipeline] Reel build exception: {e}")
            return None

    def _build_tiktok_cut(self, raw_path, slug, title, subtitle_segments=None,
                          hook_offset=0, silence_end=None):
        """TikTok cut: hook-trimmed, capped at tiktok_cut_max_seconds (35s)."""
        max_end = hook_offset + CONFIG.get("tiktok_cut_max_seconds", 35)
        capped_end = min(silence_end, max_end) if silence_end is not None else max_end
        path = self._build_reel(raw_path, slug, title, subtitle_segments,
                                hook_offset=hook_offset, silence_end=capped_end)
        if not path:
            return None
        tiktok_path = str(self.output_dir / f"{slug}_tiktok.mp4")
        try:
            os.rename(path, tiktok_path)
        except Exception:
            tiktok_path = path
        return tiktok_path

    def _build_shorts_cut(self, raw_path, slug, title, subtitle_segments=None,
                          hook_offset=0, silence_end=None):
        """Shorts cut: starts shorts_lead_in_seconds earlier, capped at 55s. No hook overlay."""
        lead_in = CONFIG.get("shorts_lead_in_seconds", 7)
        shorts_offset = max(0.0, hook_offset - lead_in)
        max_end = shorts_offset + CONFIG.get("shorts_cut_max_seconds", 55)
        capped_end = min(silence_end, max_end) if silence_end is not None else max_end
        # Temporary slug avoids collision with TikTok reel output name
        tmp_slug = f"{slug}_shorts_tmp"
        path = self._build_reel(raw_path, tmp_slug, title, subtitle_segments,
                                hook_offset=shorts_offset, silence_end=capped_end)
        if not path:
            return None
        shorts_path = str(self.output_dir / f"{slug}_shorts.mp4")
        try:
            os.rename(path, shorts_path)
        except Exception:
            shorts_path = path
        return shorts_path

    def _apply_hook_overlay(self, tiktok_path: str, hook_text: str, slug: str):
        """
        Burns hook_text into center-frame of tiktok_cut for the first 2.5s.
        Returns (path, applied_bool). On failure returns original path + False.
        """
        out_path = str(self.output_dir / f"{slug}_tiktok_hooked.mp4")
        san_text = self._sanitize(hook_text, max_len=80)   # strips quotes, colons, etc.

        duration   = CONFIG.get("hook_overlay_duration",     2.5)
        font       = CONFIG.get("hook_overlay_font",         "Impact")
        fontsize   = CONFIG.get("hook_overlay_fontsize",     72)
        color      = CONFIG.get("hook_overlay_color",        "white")
        border_w   = CONFIG.get("hook_overlay_border_w",     4)
        bdr_color  = CONFIG.get("hook_overlay_border_color", "black")

        vf = (
            f"drawtext=text='{san_text}'"
            f":font={font}:fontsize={fontsize}:fontcolor={color}"
            f":borderw={border_w}:bordercolor={bdr_color}"
            f":x=(w-text_w)/2:y=(h-text_h)/2"
            f":enable='between(t,0,{duration})'"
        )

        cmd = [
            "ffmpeg", "-y", "-i", tiktok_path,
            "-vf", vf,
            "-c:v", "libx264", "-preset", "fast", "-crf", "22",
            "-c:a", "copy", out_path,
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if result.returncode == 0 and os.path.exists(out_path):
                try: os.remove(tiktok_path)
                except Exception: pass
                try: os.rename(out_path, tiktok_path)
                except Exception: tiktok_path = out_path
                print(f"[Pipeline] Hook overlay applied: '{san_text[:50]}'")
                return tiktok_path, True
            print(f"[Pipeline] Hook overlay failed:\n{result.stderr[-600:]}")
        except Exception as e:
            print(f"[Pipeline] Hook overlay exception: {e}")
        return tiktok_path, False

    def _get_reel_duration(self, reel_path: str) -> float:
        """Return duration of the built reel in seconds via ffprobe."""
        try:
            probe = subprocess.run([
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", reel_path
            ], capture_output=True, text=True, timeout=10)
            return float(probe.stdout.strip())
        except Exception:
            return 0.0

    def _is_duplicate(self, raw_path: str, slug: str) -> bool:
        """
        Audio fingerprint duplicate check. Hashes the first 5s of audio.
        Returns True if this moment was already captured recently.
        """
        import hashlib
        fingerprints_file = self.output_dir / "fingerprints.json"
        try:
            result = subprocess.run([
                "ffmpeg", "-i", raw_path,
                "-t", "5", "-vn", "-acodec", "pcm_s16le", "-f", "wav", "-"
            ], capture_output=True, timeout=15)
            if not result.stdout:
                return False
            fp = hashlib.md5(result.stdout).hexdigest()
        except Exception:
            return False

        try:
            fps = json.loads(fingerprints_file.read_text()) if fingerprints_file.exists() else {}
        except Exception:
            fps = {}

        if fp in fps:
            print(f"[Pipeline] Duplicate fingerprint — same as {fps[fp]}")
            return True

        fps[fp] = slug
        # Prune to keep only last 500 fingerprints
        if len(fps) > 500:
            keys = list(fps.keys())
            fps = {k: fps[k] for k in keys[-500:]}
        try:
            fingerprints_file.write_text(json.dumps(fps, indent=2))
        except Exception:
            pass
        return False

    def _write_queue_entry(self, slug: str, tiktok_path: str, shorts_path: str | None,
                           thumb_path: str | None,
                           title: str, tiktok_caption: str, instagram_caption: str,
                           hook_text_overlay: str, hook_overlay_applied: bool,
                           hashtags: list,
                           hype_score: float, hype_tier: int, hype_reasons: list,
                           tiktok_dur: float, shorts_dur: float,
                           subtitle_burned: bool, game_tag: str,
                           moment_type: str = "unknown",
                           exploration: bool = False,
                           campaign: dict | None = None):
        """
        Write the clip into /clips/queue/{slug}/ with post_data.json.
        Both tiktok_cut.mp4 and shorts_cut.mp4 are moved into the queue dir.
        """
        streamer = self.state.streamer_name

        if campaign is None:
            from campaign_tracker import best_campaign_for_streamer
            campaign = best_campaign_for_streamer(streamer.lower())

        req_hashtags = campaign.get("required_hashtags", []) if campaign else []
        cap_prefix   = campaign.get("required_caption_prefix", "") if campaign else ""
        rate_per_1k  = campaign.get("rate_per_1k_views", 0.0) if campaign else 0.0

        caption_parts = [p for p in [cap_prefix, tiktok_caption] if p]
        final_tiktok_caption = " ".join(caption_parts)

        # ── Set up queue directory ───────────────────────────────────────────
        clips_base = Path(CONFIG.get("output_dir", "./clips"))
        queue_dir  = clips_base / "queue" / slug
        queue_dir.mkdir(parents=True, exist_ok=True)

        # Move TikTok cut
        dest_tiktok = queue_dir / "tiktok_cut.mp4"
        try:
            shutil.move(tiktok_path, str(dest_tiktok))
        except Exception as e:
            print(f"[Pipeline] Could not move TikTok cut to queue: {e}")
            return None, None, None

        # Move Shorts cut (may be None if build failed)
        dest_shorts = None
        if shorts_path and os.path.exists(shorts_path):
            dest_shorts = queue_dir / "shorts_cut.mp4"
            try:
                shutil.move(shorts_path, str(dest_shorts))
            except Exception:
                dest_shorts = None

        # Move thumbnail
        dest_thumb = None
        if thumb_path and os.path.exists(thumb_path):
            dest_thumb = queue_dir / "thumbnail.jpg"
            try:
                shutil.move(thumb_path, str(dest_thumb))
            except Exception:
                dest_thumb = None

        # ── YouTube description ───────────────────────────────────────────────
        yt_desc = (
            f"{streamer.upper()} on Kick 🔥💰\n\n"
            f"🔔 Subscribe for daily clips\n\n"
            f"{' '.join(hashtags)}"
        )

        yt_enabled = CONFIG.get("youtube_upload_enabled", False)
        now = datetime.datetime.now().isoformat()

        # ── New Section 7 schema ─────────────────────────────────────────────
        post_data = {
            "slug":     slug,
            "streamer": streamer,
            "game_tag": game_tag,
            "created_at": now,

            "video_files": {
                "tiktok_cut":  str(dest_tiktok),
                "shorts_cut":  str(dest_shorts) if dest_shorts else None,
                "thumbnail":   str(dest_thumb)  if dest_thumb  else None,
            },

            "video_specs": {
                "tiktok_duration_seconds": round(tiktok_dur, 2),
                "shorts_duration_seconds": round(shorts_dur, 2),
                "subtitle_burned":         subtitle_burned,
                "hook_overlay_applied":    hook_overlay_applied,
                "hype_score":              round(hype_score, 3),
                "hype_tier":               hype_tier,
                "hype_reasons":            hype_reasons,
                "moment_type":             moment_type,
                "exploration":             exploration,
                "viewer_count":            self.state.current_viewers,
            },

            "captions": {
                "tiktok":            final_tiktok_caption,
                "instagram":         instagram_caption,
                "youtube_title":     title,
                "youtube_description": yt_desc,
                "hook_text_overlay": hook_text_overlay,
                "hashtags":          hashtags,
                "required_hashtags": req_hashtags,
            },

            # Nested per-platform post tracking
            "post_status": {
                "tiktok": {
                    "status":    "pending",
                    "posted_at": None,
                    "post_url":  None,
                    "views":     0,
                },
                "instagram": {
                    "status":    "pending",
                    "posted_at": None,
                    "post_url":  None,
                    "views":     0,
                },
                "youtube": {
                    "status":    "pending" if yt_enabled else "skipped",
                    "posted_at": None,
                    "post_url":  None,
                    "views":     0,
                },
            },

            "campaign_submission": {
                "campaign_id":    campaign["id"]              if campaign else None,
                "campaign_name":  campaign.get("campaign_name")  if campaign else None,
                "platform":       campaign.get("platform")       if campaign else None,
                "rate_per_1k":    rate_per_1k,
                "submission_url": campaign.get("submission_url") if campaign else None,
                "submitted":      False,
                "submitted_at":   None,
            },

            "earnings": {
                "estimated_total": 0.0,
                "per_platform": {
                    "tiktok":    0.0,
                    "instagram": 0.0,
                    "youtube":   0.0,
                },
            },
        }

        with open(queue_dir / "post_data.json", "w") as f:
            json.dump(post_data, f, indent=2)

        campaign_str = (
            f" [{campaign.get('campaign_name', '')} "
            f"${rate_per_1k}/1K | T{hype_tier}]"
        ) if campaign else f" [T{hype_tier}]"
        print(f"[Queue] Added: {slug}{campaign_str}")
        print(f"[Queue] TikTok: {tiktok_dur:.1f}s  Shorts: {shorts_dur:.1f}s  "
              f"Overlay: {'yes' if hook_overlay_applied else 'NO'}")

        return (
            str(dest_tiktok),
            str(dest_shorts) if dest_shorts else None,
            str(dest_thumb)  if dest_thumb  else None,
        )

    def _find_hook_offset(self, trigger_time: float, clip_duration: float) -> float:
        """
        Find the 3-second chat density peak within the clip window and return an
        offset to trim the dead intro. Capped at 15s so clips don't become too short.
        """
        clip_start = trigger_time - clip_duration
        with self.state.lock:
            msgs = [(t,) for t, _, _ in self.state.chat_messages
                    if clip_start <= t <= trigger_time]

        if len(msgs) < 5:
            return 0.0   # not enough data to be confident

        window = 3.0
        best_count = 0
        best_t = clip_start
        for (t,) in msgs:
            win_end = min(t + window, trigger_time)
            count = sum(1 for (t2,) in msgs if t <= t2 <= win_end)
            if count > best_count:
                best_count = count
                best_t = t

        # Back up 3.5s before the chat-density peak: chat reacts 3-8s AFTER the
        # visual moment, so we start earlier to capture the setup, not just the
        # aftermath. Never more than 15s in (keep the clip long enough).
        raw_offset = max(0.0, best_t - clip_start - 3.5)
        offset = min(raw_offset, 15.0)
        if offset > 1.5:
            print(f"[Pipeline] Hook offset {offset:.1f}s — peak chat density found")
        return offset

    def _find_silence_end(self, raw_path: str):
        """
        Detect trailing silence in the raw clip. Returns the timestamp to trim to,
        or None if no significant trailing silence is found.
        """
        try:
            result = subprocess.run([
                "ffmpeg", "-i", raw_path,
                "-af", "silencedetect=noise=-35dB:duration=0.5",
                "-f", "null", "-"
            ], capture_output=True, text=True, timeout=30)

            starts = [float(x) for x in re.findall(r'silence_start:\s*([\d.]+)', result.stderr)]
            if not starts:
                return None

            probe = subprocess.run([
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", raw_path
            ], capture_output=True, text=True, timeout=10)
            duration = float(probe.stdout.strip())

            last_start = starts[-1]
            # Only trim if silence starts within the last 6 seconds and leaves ≥20s of content
            if duration - last_start <= 6.0 and last_start >= 20.0:
                trim_to = last_start + 0.3   # keep a tiny breath after last word
                print(f"[Pipeline] Trailing silence at {last_start:.1f}s — trimming to {trim_to:.1f}s")
                return trim_to
        except Exception as e:
            print(f"[Pipeline] Silence detect skipped: {e}")
        return None

    def _generate_thumbnail(self, reel_path: str, title: str, slug: str):
        """
        Extract the 3-second frame from the finished reel and add a text bar overlay.
        Returns the thumbnail path, or None on failure.
        """
        thumb_path = str(self.output_dir / f"{slug}_thumb.jpg")
        san = self._sanitize
        streamer = san(self.state.streamer_name.upper(), 20)
        title_text = san(title, 32)

        try:
            result = subprocess.run([
                "ffmpeg", "-y",
                "-ss", "3", "-i", reel_path, "-frames:v", "1",
                "-vf", (
                    "drawbox=x=0:y=1680:w=iw:h=240:color=black@0.75:t=fill,"
                    f"drawtext=text='{title_text}':fontsize=46:fontcolor=0xFFD700"
                    f":shadowcolor=black:shadowx=2:shadowy=2:x=(w-text_w)/2:y=1700,"
                    f"drawtext=text='{streamer}':fontsize=30:fontcolor=white"
                    f":shadowcolor=black:shadowx=1:shadowy=1:x=(w-text_w)/2:y=1760"
                ),
                thumb_path
            ], capture_output=True, text=True, timeout=30)

            if result.returncode == 0 and os.path.exists(thumb_path):
                print(f"[Pipeline] Thumbnail generated: {Path(thumb_path).name}")
                return thumb_path
            print(f"[Pipeline] Thumbnail ffmpeg error: {result.stderr[-300:]}")
        except Exception as e:
            print(f"[Pipeline] Thumbnail generation failed: {e}")
        return None

    def _transcribe_clip(self, raw_path, slug):
        """
        Transcribe with faster-whisper and re-chunk into short, word-timed caption
        groups — the fast 3-word ALL-CAPS style modern viral clips use, instead of
        long static phrases. Returns [(start, end, TEXT), ...] or [] if unavailable.
        """
        if not CONFIG.get("subtitles_enabled", True):
            return []   # subtitles disabled in config
        try:
            from faster_whisper import WhisperModel
            global _whisper_model
            if _whisper_model is None:
                print("[Pipeline] Loading Whisper small.en model (first time, ~240MB)...")
                # small.en is notably more accurate than base on noisy stream audio
                # (music + hype + accents) — fixes garbled/wrong-word captions.
                _whisper_model = WhisperModel("small.en", device="cpu", compute_type="int8")
            print("[Pipeline] Transcribing audio...")
            segments, _ = _whisper_model.transcribe(
                raw_path, beam_size=5, language="en",
                vad_filter=True,        # skip silent sections
                word_timestamps=True,   # per-word timing for fast caption chunks
            )
            chunks = self._chunk_words(segments)
            print(f"[Pipeline] Transcription: {len(chunks)} caption groups")
            return chunks
        except ImportError:
            print("[Pipeline] faster-whisper not installed — skipping subtitles")
            return []
        except Exception as e:
            print(f"[Pipeline] Transcription error: {e}")
            return []

    @staticmethod
    def _chunk_words(segments, max_words=3, max_gap=0.6):
        """
        Group Whisper word timings into short caption chunks (≤ max_words, broken on
        pauses > max_gap). Falls back to segment-level timing when word timestamps
        are absent. Text is upper-cased for the punchy short-form caption look.
        """
        words = []
        for seg in segments:
            seg_words = getattr(seg, "words", None)
            if seg_words:
                for w in seg_words:
                    t = (w.word or "").strip()
                    if t:
                        words.append((w.start, w.end, t))
            else:
                t = (seg.text or "").strip()
                if t:
                    words.append((seg.start, seg.end, t))

        groups, cur = [], []
        for start, end, word in words:
            if cur and (len(cur) >= max_words or start - cur[-1][1] > max_gap):
                groups.append(cur)
                cur = []
            cur.append((start, end, word))
        if cur:
            groups.append(cur)

        out = []
        for g in groups:
            text = " ".join(w for _, _, w in g).upper().strip()
            if text:
                out.append((g[0][0], g[-1][1], text))
        return out

    def _write_ass(self, segments, out_path):
        """Write TikTok-style ASS subtitle file. Returns True on success."""
        def ts(s):
            h = int(s // 3600)
            m = int((s % 3600) // 60)
            sec = s % 60
            return f"{h:d}:{m:02d}:{sec:05.2f}"

        # ASS colours are &HAABBGGRR (alpha, blue, green, red)
        # White text, black outline, bold — classic TikTok caption look
        header = (
            "[Script Info]\n"
            "ScriptType: v4.00+\n"
            "PlayResX: 1080\n"
            "PlayResY: 1920\n"
            "WrapStyle: 1\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            # Heavy white text (Arial Black), thick black outline + soft drop shadow,
            # bottom-center anchor (2) lifted by MarginV into the lower-middle — the
            # modern auto-caption position: clear of the bottom Shorts UI and the top
            # title band, without covering the action dead-centre.
            "Style: Default,Arial Black,72,&H00FFFFFF,&H000000FF,&H00000000,&H96000000,"
            "-1,0,0,0,100,100,0,0,1,6,2,2,70,70,640,1\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        )
        try:
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(header)
                for start, end, text in segments:
                    # Word-wrap at ~16 chars so a wide 3-word chunk splits onto two
                    # lines instead of overflowing the 1080px frame at this font size.
                    if len(text) > 16:
                        words = text.split()
                        mid = max(1, len(words) // 2)
                        text = " ".join(words[:mid]) + r"\N" + " ".join(words[mid:])
                    f.write(
                        f"Dialogue: 0,{ts(start)},{ts(end)},Default,,0,0,0,,{text}\n"
                    )
            return True
        except Exception as e:
            print(f"[Pipeline] ASS write error: {e}")
            return False

    def _generate_ai_content(self, chat_lines, reasons, game_tag: str = "gaming"):
        """
        Ask Claude for: YouTube title, TikTok caption, Instagram caption,
        hook text overlay, and 5 clip-specific hashtags.
        game_tag comes from campaign.content_category ("osrs"/"gambling"/"variety"/"gaming").
        Returns (title, tiktok_caption, instagram_caption, hook_text, tags).
        Falls back to heuristics if the API is unavailable.
        """
        streamer = self.state.streamer_name
        viewers  = self.state.current_viewers

        if game_tag == "osrs":
            context_hint = "Old School RuneScape (OSRS) streamer clip. OSRS gaming audience."
        elif game_tag == "gambling":
            context_hint = "online slots/gambling stream clip. Audience loves big wins and reactions."
        else:
            context_hint = "variety/IRL Kick streamer clip. Audience loves drama, reactions, funny moments."

        try:
            import anthropic
            api_key = os.environ.get("ANTHROPIC_API_KEY")
            if api_key:
                client      = anthropic.Anthropic(api_key=api_key)
                chat_sample = "\n".join(chat_lines[-12:]) if chat_lines else "(no chat)"
                trigger     = ", ".join(reasons)
                prompt = (
                    f"You are writing social media metadata for a viral short-form clip from a {context_hint}\n\n"
                    f"Streamer: {streamer}\n"
                    f"Hype trigger: {trigger}\n"
                    f"Peak viewers: {viewers:,}\n"
                    f"Recent chat:\n{chat_sample}\n\n"
                    f"Output a JSON object with EXACTLY these keys (no other text, no markdown fences):\n"
                    f'{{\n'
                    f'  "youtube_title": "max 9 words, ALL CAPS where natural, clickbait — for YouTube search",\n'
                    f'  "tiktok_caption": "max 120 chars, casual punchy, no generic hashtags, 1 emoji max. Hook first — no intros",\n'
                    f'  "instagram_caption": "max 140 chars, slightly warmer tone, include a save/share prompt",\n'
                    f'  "hook_text_overlay": "max 6 words shown as large text on first frame — creates curiosity or shows outcome",\n'
                    f'  "clip_tags": ["#tag1", "#tag2", "#tag3", "#tag4", "#tag5"],\n'
                    f'  "moment_type": "ONE of: big_win, fail, funny, clutch, drama, reaction, skill, scary, wholesome, other"\n'
                    f'}}\n\n'
                    f"Rules:\n"
                    f"- Never start captions with Check out / Here is / Watch\n"
                    f"- Do NOT use #fyp #foryou #foryoupage #viral #trending #gaming #kick — added elsewhere\n"
                    f"- clip_tags must be specific to this moment (e.g. #PKing #BigWin #Clutch)\n"
                    f"- hook_text_overlay must work MUTED — no audio assumed"
                )
                resp = client.messages.create(
                    model="claude-haiku-4-5-20251001",
                    max_tokens=300,
                    messages=[{"role": "user", "content": prompt}]
                )
                raw = resp.content[0].text.strip()
                # Strip markdown fences if present
                if raw.startswith("```"):
                    raw = "\n".join(raw.splitlines()[1:])
                if raw.endswith("```"):
                    raw = "\n".join(raw.splitlines()[:-1])

                parsed = json.loads(raw)
                title     = parsed.get("youtube_title", "").strip('"\'')
                tiktok    = parsed.get("tiktok_caption", "").strip('"\'')
                instagram = parsed.get("instagram_caption", "").strip('"\'')
                hook      = parsed.get("hook_text_overlay", "").strip('"\'')
                tags_raw  = parsed.get("clip_tags", [])
                tags = []
                for t in tags_raw:
                    t = str(t).strip()
                    if t and not t.startswith("#"):
                        t = "#" + t
                    if t:
                        tags.append(t)

                moment_type = str(parsed.get("moment_type", "other")).strip().lower() or "other"

                if title:
                    print(f"[Pipeline] AI title:   {title}")
                    print(f"[Pipeline] AI caption: {tiktok}")
                    print(f"[Pipeline] AI hook:    {hook}")
                    print(f"[Pipeline] AI moment: {moment_type}")
                    return title, tiktok, instagram, hook, tags[:5], moment_type
        except Exception as e:
            print(f"[Pipeline] AI content skipped: {e}")

        # Heuristic fallback (no AI key). Never expose internal z-score / trigger
        # jargon in user-facing titles — pick from a clean, viral-style pool.
        import random
        S = streamer.upper()
        title_pool = [
            f"{S} HITS IT BIG 🤑",
            f"{S} GOES ABSOLUTELY CRAZY 😱",
            f"INSANE {S} MOMENT 🔥",
            f"{S} IS ON FIRE 🔥",
            f"YOU HAVE TO SEE THIS 👀",
            f"{S} WENT NUTS 🎰",
        ]
        hook_pool = [f"{S} 🔥", "NO WAY 😱", "INSANE 🤯", f"WATCH {S} 👀"]
        fallback_title  = random.choice(title_pool)
        fallback_tiktok = f"{streamer} on Kick 🔥"
        fallback_ig     = f"{streamer} on Kick 🔥 follow for more"
        fallback_hook   = random.choice(hook_pool)
        return fallback_title, fallback_tiktok, fallback_ig, fallback_hook, [], "unknown"



# ─── Active Monitor ──────────────────────────────────────────────────────────

class ActiveMonitor:
    """
    Full monitoring stack for one campaign streamer.
    Started by watchlist_daemon.py when a campaign streamer goes live.
    Stopped and cleaned up when the stream ends.
    """

    def __init__(self, kick_channel: str, campaign: dict):
        self.name           = kick_channel
        self._campaign      = campaign
        self.state          = StreamState(kick_channel, "kick")
        self._stop          = threading.Event()
        self._monitor       = None
        self._pipeline      = None
        self._audio_detector = None

    def start(self):
        try:
            self._monitor = KickMonitor(self.state)
            self._pipeline = ClipPipeline(self.state, kick_monitor=self._monitor)
        except Exception as e:
            print(f"[{self.name}] Monitor init failed: {e}")
            return

        threading.Thread(target=self._monitor.poll_viewer_count, daemon=True,
                         name=f"{self.name}-poll").start()
        threading.Thread(target=self._monitor.connect_chat, daemon=True,
                         name=f"{self.name}-chat").start()
        threading.Thread(target=self._run_detector, daemon=True,
                         name=f"{self.name}-detect").start()

        # Start rolling buffer immediately — don't wait for a spike
        if hasattr(self._monitor, "ensure_buffer_running"):
            threading.Thread(target=self._monitor.ensure_buffer_running, daemon=True,
                             name=f"{self.name}-buffer").start()

        # Start audio spike detector — reads buffer segments for crowd noise Z-score
        def _get_buffer():
            return getattr(self._monitor, "_buffer", None)

        self._audio_detector = AudioSpikeDetector(self.state, _get_buffer)
        self._audio_detector.start()   # start() spawns its own daemon thread internally

    def stop(self):
        self._stop.set()
        if self._audio_detector:
            self._audio_detector.stop()
        if self._monitor and hasattr(self._monitor, "_buffer") and self._monitor._buffer:
            self._monitor._buffer.stop()

    def _run_detector(self):
        if not self._pipeline:
            return
        # Pass campaign so SpikeDetector can read per-campaign session cap
        detector = SpikeDetector(self.state, self._pipeline, campaign=self._campaign)
        while not self._stop.is_set():
            self._stop.wait(timeout=CONFIG["spike_check_interval_seconds"])
            if not self._stop.is_set():
                detector._check()

    @property
    def clips_made(self) -> int:
        return self.state.clips_made if self.state else 0

    @property
    def chat_velocity(self) -> float:
        return self.state.chat_velocity() if self.state else 0.0

    @property
    def viewers(self) -> int:
        return self.state.current_viewers if self.state else 0


# TopNManager and ServiceStatusDisplay have been removed.
# The watchlist is now driven exclusively by campaigns.json via watchlist_daemon.py.
