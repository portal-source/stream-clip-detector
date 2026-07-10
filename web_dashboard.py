"""
web_dashboard.py — Clip management dashboard for the Kick Auto-Clipper.

Usage:  python web_dashboard.py
        pip install flask   (if not already)
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from config import CONFIG

try:
    from flask import Flask, jsonify, request, Response, send_file
except ImportError:
    print("Flask not installed.  Run:  pip install flask")
    sys.exit(1)

CLIPS_BASE   = Path(CONFIG.get("output_dir", "./clips"))
QUEUE_DIR    = CLIPS_BASE / "queue"
POSTED_DIR   = CLIPS_BASE / "posted"
ARCHIVED_DIR = CLIPS_BASE / "archived"
BACKUP_DIR   = Path("_reset_backup")   # holds the last reset's data so it can be undone
STATUS_FILE  = Path("status") / "daemon_status.json"

# State files wiped on reset (clip ratings + learned model)
_STATE_FILES = ["performance.json", "learned_threshold.json",
                "streamer_tuning.json", "fingerprints.json", "schedule.json"]
PORT = 5174
app = Flask(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _post_status(data, platform):
    st = (data.get("post_status") or {}).get(platform, "pending")
    return st if isinstance(st, str) else (st or {}).get("status", "pending")

def _age_str(created_at):
    try:
        delta = datetime.now() - datetime.fromisoformat(created_at)
        mins = int(delta.total_seconds() / 60)
        if mins < 60:
            return f"{mins}m ago"
        h, m = divmod(mins, 60)
        return f"{h}h {m}m ago" if m else f"{h}h ago"
    except Exception:
        return "?"

def _load_clip(d):
    pd = d / "post_data.json"
    if not pd.exists():
        return None
    try:
        with open(pd, encoding="utf-8") as f:
            data = json.load(f)
        data["_age_str"] = _age_str(data.get("created_at", ""))
        data["_dir"] = str(d)
        return data
    except Exception:
        return None

def load_queue_clips():
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    clips = []
    for d in sorted(QUEUE_DIR.iterdir()):
        if d.is_dir():
            c = _load_clip(d)
            if c:
                clips.append(c)
    clips.sort(key=lambda x: x.get("created_at", ""), reverse=True)   # newest first
    return clips

def load_posted_clips():
    if not POSTED_DIR.exists():
        return []
    clips = []
    for d in POSTED_DIR.iterdir():
        if d.is_dir():
            c = _load_clip(d)
            if c:
                clips.append(c)
    clips.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return clips[:20]

def save_post_data(clip_dir, data):
    tmp = {k: v for k, v in data.items() if not k.startswith("_")}
    with open(Path(clip_dir) / "post_data.json", "w") as f:
        json.dump(tmp, f, indent=2)

def load_daemon_status():
    try:
        with open(STATUS_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return HTML, 200, {"Content-Type": "text/html; charset=utf-8"}

@app.route("/api/data")
def api_data():
    clips  = load_queue_clips()
    posted = load_posted_clips()
    daemon = load_daemon_status()

    campaigns = []
    try:
        from campaign_tracker import get_active_campaigns
        for c in get_active_campaigns()[:6]:
            campaigns.append({
                "name":    c.get("campaign_name", ""),
                "channel": c.get("kick_channel") or c.get("streamer_slug", ""),
                "rate":    c.get("rate_per_1k_views", 0),
            })
    except Exception:
        pass

    return jsonify({
        "clips":         clips,
        "posted":        posted,
        "daemon":        daemon,
        "campaigns":     campaigns,
        "primary_niche": str(CONFIG.get("dashboard_primary_niche", "")).lower(),
        "can_undo":      BACKUP_DIR.exists(),
    })


@app.route("/api/clips/<slug>/upload_youtube", methods=["POST"])
def upload_youtube_clip(slug):
    """Actually upload the clip to YouTube. Uses shorts_cut.mp4."""
    try:
        from youtube_uploader import upload_to_youtube
    except ImportError:
        return jsonify({"ok": False, "error": "youtube_uploader not available"}), 500

    for base in (QUEUE_DIR, POSTED_DIR):
        clip_dir = base / slug
        pd_path  = clip_dir / "post_data.json"
        if not pd_path.exists():
            continue

        with open(pd_path) as f:
            data = json.load(f)

        # Prefer shorts_cut, fall back to tiktok_cut or raw clip
        video = None
        for name in ("shorts_cut.mp4", "tiktok_cut.mp4", "clip.mp4"):
            p = clip_dir / name
            if p.exists():
                video = p
                break
        if not video:
            return jsonify({"ok": False, "error": "No video file found in clip folder"}), 404

        # Build title and description from post_data
        specs    = data.get("video_specs") or {}
        caps     = data.get("captions") or {}
        streamer = (data.get("streamer") or "").upper()
        hook     = caps.get("hook_text_overlay") or data.get("hook_text_overlay", "")
        title    = (hook or f"{streamer} Stream Highlight")[:100]
        hashtags = " ".join(
            (caps.get("hashtags") or data.get("hashtags") or []) +
            (caps.get("required_hashtags") or data.get("required_hashtags") or [])
        )
        desc = (caps.get("youtube") or
                f"{streamer} highlight — auto-clipped during a hype moment.\n\n{hashtags}")
        game_tag = data.get("content_category")
        thumb    = clip_dir / "thumbnail.jpg"

        url = upload_to_youtube(
            str(video), title, desc,
            game_tag=game_tag,
            thumb_path=str(thumb) if thumb.exists() else None,
            force_now=True,   # manual click — bypass the peak-time posting window
        )

        if url and url not in ("MISSING", "TOO_SMALL"):
            # Record success in post_data
            status = data.setdefault("post_status", {})
            status["youtube"] = {
                "status": "posted",
                "posted_at": datetime.now().isoformat(),
                "post_url": url,
                "views": 0,
            }
            # Implicit training: choosing to post a clip is a strong "great" signal.
            if data.get("manual_rating") is None:
                data["manual_rating"] = 5
                try:
                    from performance_tracker import compute_quality_threshold
                    compute_quality_threshold()
                except Exception:
                    pass
            # Move from queue → posted
            if base == QUEUE_DIR:
                dest = POSTED_DIR / slug
                POSTED_DIR.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.move(str(clip_dir), str(dest))
                save_post_data(dest, data)
            else:
                save_post_data(clip_dir, data)
            return jsonify({"ok": True, "url": url})

        if url is None:
            return jsonify({
                "ok": False,
                "queued": True,
                "error": "Outside posting window or rate limited — clip queued for auto-upload",
            })

        return jsonify({"ok": False, "error": f"Upload skipped ({url})"})

    return jsonify({"ok": False, "error": "Clip not found"}), 404


@app.route("/api/clips/<slug>/mark", methods=["POST"])
def mark_clip(slug):
    """Mark a clip as manually posted on TikTok or Instagram."""
    platform = (request.json or {}).get("platform")
    if not platform:
        return jsonify({"ok": False, "error": "platform required"}), 400
    if platform == "youtube":
        return jsonify({"ok": False, "error": "Use Upload to YouTube button instead"}), 400

    for base in (QUEUE_DIR, POSTED_DIR):
        clip_dir = base / slug
        if not (clip_dir / "post_data.json").exists():
            continue
        with open(clip_dir / "post_data.json") as f:
            data = json.load(f)
        status = data.setdefault("post_status", {})
        status[platform] = {"status": "posted", "posted_at": datetime.now().isoformat(), "views": 0}
        save_post_data(clip_dir, data)
        if base == QUEUE_DIR:
            dest = POSTED_DIR / slug
            POSTED_DIR.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                shutil.rmtree(dest)
            shutil.move(str(clip_dir), str(dest))
        return jsonify({"ok": True})

    return jsonify({"ok": False, "error": "Clip not found"}), 404


@app.route("/api/clips/<slug>/archive", methods=["POST"])
def archive_clip(slug):
    for base in (QUEUE_DIR, POSTED_DIR):
        clip_dir = base / slug
        if clip_dir.exists():
            try:
                # Implicit training: rejecting a clip is a "bad" signal (unless already rated).
                pd = clip_dir / "post_data.json"
                if pd.exists():
                    with open(pd, encoding="utf-8") as f:
                        data = json.load(f)
                    if data.get("manual_rating") is None:
                        data["manual_rating"] = 1
                        save_post_data(clip_dir, data)
                dest = ARCHIVED_DIR / slug
                ARCHIVED_DIR.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.move(str(clip_dir), str(dest))
                try:
                    from performance_tracker import compute_quality_threshold
                    compute_quality_threshold()
                except Exception:
                    pass
                return jsonify({"ok": True})
            except Exception as e:
                return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": False, "error": "Not found"}), 404


@app.route("/api/clips/<slug>/folder", methods=["POST"])
def open_folder(slug):
    for base in (QUEUE_DIR, POSTED_DIR):
        p = base / slug
        if p.exists():
            try:
                if sys.platform == "win32":
                    os.startfile(str(p))
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(p)])
                else:
                    subprocess.Popen(["xdg-open", str(p)])
                return jsonify({"ok": True})
            except Exception as e:
                return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": False, "error": "Not found"}), 404


@app.route("/api/clips/<slug>/preview", methods=["POST"])
def preview_clip(slug):
    for base in (QUEUE_DIR, POSTED_DIR):
        for name in ("tiktok_cut.mp4", "shorts_cut.mp4", "clip.mp4"):
            p = base / slug / name
            if p.exists():
                try:
                    if sys.platform == "win32":
                        os.startfile(str(p))
                    elif sys.platform == "darwin":
                        subprocess.Popen(["open", str(p)])
                    else:
                        subprocess.Popen(["xdg-open", str(p)])
                    return jsonify({"ok": True, "file": name})
                except Exception as e:
                    return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": False, "error": "No video file found"}), 404


@app.route("/api/clips/<slug>/video")
def clip_video(slug):
    """Stream the clip's video so it can play inline in the dashboard (HTML5 <video>).
    Serves the shorts cut (the YouTube version) by default; supports HTTP range
    requests so the player can seek."""
    cut = request.args.get("cut")
    names = [cut] if cut else ["shorts_cut.mp4", "tiktok_cut.mp4", "clip.mp4"]
    for base in (QUEUE_DIR, POSTED_DIR):
        for name in names:
            p = base / slug / name
            if name and p.exists():
                return send_file(str(p), mimetype="video/mp4", conditional=True)
    return "not found", 404


@app.route("/api/clips/<slug>/caption")
def get_caption(slug):
    for base in (QUEUE_DIR, POSTED_DIR):
        p = base / slug / "post_data.json"
        if p.exists():
            try:
                with open(p) as f:
                    data = json.load(f)
                caps = data.get("captions") or {}
                body = caps.get("tiktok") or data.get("tiktok_caption", "")
                tags = " ".join(
                    (caps.get("hashtags") or data.get("hashtags") or []) +
                    (caps.get("required_hashtags") or data.get("required_hashtags") or [])
                )
                return jsonify({"ok": True, "caption": "\n".join(x for x in [body, tags] if x)})
            except Exception:
                pass
    return jsonify({"ok": False, "caption": ""}), 404


def _apply_rating(slug, rating):
    """Write a 1-5 rating (or None) to a clip's post_data and refresh the learned quality
    bar. Returns True if the clip was found. Used by explicit stars and implicit actions."""
    for base in (QUEUE_DIR, POSTED_DIR, ARCHIVED_DIR):
        clip_dir = base / slug
        if (clip_dir / "post_data.json").exists():
            with open(clip_dir / "post_data.json", encoding="utf-8") as f:
                data = json.load(f)
            data["manual_rating"] = rating
            save_post_data(clip_dir, data)
            try:
                from performance_tracker import compute_quality_threshold
                compute_quality_threshold()
            except Exception:
                pass
            return True
    return False


@app.route("/api/clips/<slug>/rate", methods=["POST"])
def rate_clip(slug):
    """Record a 1-5 star rating on a clip (training signal). None clears it."""
    rating = (request.json or {}).get("rating")
    if rating is not None and not (isinstance(rating, int) and 1 <= rating <= 5):
        return jsonify({"ok": False, "error": "rating must be an int 1-5, or null"}), 400
    if _apply_rating(slug, rating):
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "clip not found"}), 404


def _do_reset():
    """Wipe all clips + learned state to start the algorithm from scratch. Everything is
    MOVED into BACKUP_DIR first so the reset can be undone."""
    if BACKUP_DIR.exists():
        shutil.rmtree(BACKUP_DIR, ignore_errors=True)   # only keep the latest reset
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    for sub in ("queue", "posted", "archived"):
        src = CLIPS_BASE / sub
        if src.exists():
            shutil.move(str(src), str(BACKUP_DIR / sub))
        (CLIPS_BASE / sub).mkdir(parents=True, exist_ok=True)

    for name in _STATE_FILES:
        f = CLIPS_BASE / name
        if f.exists():
            shutil.move(str(f), str(BACKUP_DIR / name))

    for name in ("upload_queue.json", "upload_log.json"):
        f = Path(name)
        if f.exists():
            shutil.copy(str(f), str(BACKUP_DIR / name))
    json.dump([], open("upload_queue.json", "w"))
    json.dump({"date": date.today().isoformat(), "count": 0, "last_upload": 0.0},
              open("upload_log.json", "w"), indent=2)
    (BACKUP_DIR / "reset_at.txt").write_text(datetime.now().isoformat())


def _do_undo():
    """Restore the most recent reset. Returns False if there's nothing to undo."""
    if not BACKUP_DIR.exists():
        return False
    for sub in ("queue", "posted", "archived"):
        cur = CLIPS_BASE / sub
        if cur.exists():
            shutil.rmtree(cur, ignore_errors=True)
        bak = BACKUP_DIR / sub
        if bak.exists():
            shutil.move(str(bak), str(cur))
        else:
            cur.mkdir(parents=True, exist_ok=True)
    for name in _STATE_FILES:
        bak = BACKUP_DIR / name
        if bak.exists():
            shutil.move(str(bak), str(CLIPS_BASE / name))
    for name in ("upload_queue.json", "upload_log.json"):
        bak = BACKUP_DIR / name
        if bak.exists():
            shutil.copy(str(bak), name)
    shutil.rmtree(BACKUP_DIR, ignore_errors=True)
    return True


@app.route("/api/reset", methods=["POST"])
def api_reset():
    try:
        _do_reset()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/undo_reset", methods=["POST"])
def api_undo_reset():
    try:
        ok = _do_undo()
        return jsonify({"ok": ok, "error": None if ok else "Nothing to undo"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/insights")
def api_insights():
    try:
        from performance_tracker import insights
        return jsonify({"ok": True, "data": insights()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/sync_youtube", methods=["POST"])
def api_sync_youtube():
    try:
        from performance_tracker import sync_youtube, compute_streamer_tuning
        result = sync_youtube()
        # Refresh per-streamer threshold factors from the freshly-synced data
        compute_streamer_tuning()
        return jsonify({"ok": result.get("error") is None, **result})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/clips/<slug>/metrics", methods=["POST"])
def api_record_metrics(slug):
    body = request.json or {}
    platform = body.get("platform")
    views    = body.get("views")
    if platform is None or views is None:
        return jsonify({"ok": False, "error": "platform and views required"}), 400
    try:
        from performance_tracker import record_manual
        ok = record_manual(slug, platform, int(views),
                            likes=body.get("likes"))
        return jsonify({"ok": ok, "error": None if ok else "clip not found"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/stream")
def event_stream():
    """SSE — pushes 'update' when queue clip count changes."""
    def generate():
        last = -1
        while True:
            time.sleep(4)
            try:
                dirs = [d for d in QUEUE_DIR.iterdir() if d.is_dir()] if QUEUE_DIR.exists() else []
                n = len(dirs)
                if n != last:
                    last = n
                    yield "data: update\n\n"
                else:
                    yield "data: ping\n\n"
            except Exception:
                yield "data: ping\n\n"
    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── HTML ──────────────────────────────────────────────────────────────────────

HTML = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Kick Clipper</title>
<style>
:root {
  --bg:        #0c0c0e;
  --surface:   #111115;
  --card:      #17171c;
  --card-h:    #1e1e24;
  --border:    #27272f;
  --text:      #e2e2e6;
  --muted:     #65657a;
  --green:     #22c55e;
  --red:       #ef4444;
  --blue:      #4f8ef7;
  --amber:     #f59e0b;
  --white:     #f4f4f6;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  font-size: 14px;
  min-height: 100vh;
}

/* Header */
#hdr {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 0 20px;
  height: 50px;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  position: sticky;
  top: 0;
  z-index: 100;
}
.logo {
  font-size: 14px;
  font-weight: 700;
  letter-spacing: 1.5px;
  color: var(--white);
}
.logo em { color: var(--amber); font-style: normal; }
#daemon-badge {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 13px;
  color: var(--muted);
}
.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--border);
  flex-shrink: 0;
  transition: background .3s;
}
.dot.live { background: var(--green); box-shadow: 0 0 6px var(--green); }
@keyframes pulse { 0%,100%{opacity:1} 50%{opacity:.4} }
.dot.pulse { animation: pulse 2s infinite; }
.hdr-gap { flex: 1; }
#clock { font-size: 13px; color: var(--muted); font-variant-numeric: tabular-nums; }

.hdr-btn {
  font-size: 12px; font-weight: 500; padding: 5px 11px; border-radius: 5px;
  border: 1px solid var(--border); background: transparent; color: var(--muted); cursor: pointer;
}
.hdr-btn:hover { border-color: #3a3a48; color: var(--text); }
.hdr-btn-danger:hover { border-color: rgba(239,68,68,.4); color: var(--red); }

/* Tabs */
.tabbar { display: flex; gap: 6px; margin-bottom: 16px; border-bottom: 1px solid var(--border); }
.tab {
  font-size: 13px; font-weight: 600; padding: 9px 14px; background: transparent;
  border: none; border-bottom: 2px solid transparent; color: var(--muted); cursor: pointer; margin-bottom: -1px;
}
.tab:hover { color: var(--text); }
.tab.active { color: var(--white); border-bottom-color: var(--blue); }
.tab-count {
  font-size: 11px; padding: 1px 7px; border-radius: 20px; background: var(--border); color: var(--muted); margin-left: 4px;
}
.tab.active .tab-count { background: rgba(79,142,247,.2); color: var(--blue); }

/* Layout */
#layout {
  display: grid;
  grid-template-columns: 1fr 260px;
  min-height: calc(100vh - 50px);
}
#main { padding: 24px; border-right: 1px solid var(--border); }
#sidebar { padding: 24px; }

/* Section */
.sec-hdr {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 16px;
}
.sec-title {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 1.5px;
  text-transform: uppercase;
  color: var(--muted);
}
.sec-count {
  font-size: 11px;
  padding: 1px 8px;
  border-radius: 20px;
  background: var(--border);
  color: var(--muted);
  transition: background .2s, color .2s;
}
.sec-count.active { background: rgba(79,142,247,.15); color: var(--blue); }
.sec-gap { height: 36px; }

/* Empty state */
.empty {
  color: var(--muted);
  text-align: center;
  padding: 40px 20px;
  font-size: 14px;
  line-height: 1.9;
}

/* Clip card */
.card {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 16px;
  margin-bottom: 10px;
  transition: border-color .15s, background .15s;
}
.card:hover { background: var(--card-h); border-color: #34343e; }

.card-top {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.streamer {
  font-size: 15px;
  font-weight: 600;
  color: var(--white);
  flex: 1;
}
.tier {
  font-size: 10px;
  font-weight: 700;
  padding: 2px 7px;
  border-radius: 4px;
  letter-spacing: .5px;
}
.t1 { background: rgba(239,68,68,.15);  color: #f87171; }
.t2 { background: rgba(79,142,247,.15); color: #7eb5ff; }
.t3 { background: rgba(34,197,94,.15);  color: #4ade80; }
.badge-explore { background: rgba(168,85,247,.18); color: #c084fc; }
.niche-on  { font-size: 10px; font-weight: 700; padding: 2px 7px; border-radius: 4px; background: rgba(34,197,94,.18); color: #4ade80; letter-spacing:.5px; }
.niche-off { font-size: 10px; padding: 2px 7px; border-radius: 4px; background: var(--border); color: var(--muted); }
.card-offniche { opacity: .55; }
.card-offniche:hover { opacity: 1; }
.card-age { font-size: 12px; color: var(--muted); flex-shrink: 0; }

.card-meta {
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 14px;
}

/* Platform action rows */
.plat-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 0;
  border-top: 1px solid var(--border);
}
.plat-name {
  font-size: 12px;
  font-weight: 500;
  color: var(--muted);
  width: 68px;
  flex-shrink: 0;
}
.plat-info {
  flex: 1;
  font-size: 12px;
  color: var(--muted);
}
.plat-done { color: var(--green); }
.plat-url {
  font-size: 11px;
  color: var(--muted);
  margin-left: 6px;
  text-decoration: none;
}
.plat-url:hover { color: var(--text); }

/* Card footer */
.card-footer {
  display: flex;
  align-items: center;
  gap: 7px;
  padding-top: 12px;
  margin-top: 2px;
  border-top: 1px solid var(--border);
  flex-wrap: wrap;
}
.card-footer .spacer { flex: 1; }

/* Buttons */
.btn {
  font-size: 12px;
  font-weight: 500;
  padding: 5px 12px;
  border-radius: 5px;
  border: 1px solid;
  cursor: pointer;
  white-space: nowrap;
  transition: background .12s, border-color .12s, color .12s, opacity .12s;
}
.btn:disabled { opacity: .3; cursor: default; pointer-events: none; }

.btn-blue {
  background: rgba(79,142,247,.12);
  border-color: rgba(79,142,247,.3);
  color: var(--blue);
}
.btn-blue:hover { background: rgba(79,142,247,.22); border-color: var(--blue); }

.btn-green {
  background: rgba(34,197,94,.1);
  border-color: rgba(34,197,94,.3);
  color: var(--green);
}
.btn-green:hover { background: rgba(34,197,94,.2); border-color: var(--green); }

.btn-ghost {
  background: transparent;
  border-color: var(--border);
  color: var(--muted);
}
.btn-ghost:hover { border-color: #3a3a48; color: var(--text); }

.btn-danger {
  background: transparent;
  border-color: transparent;
  color: var(--muted);
  padding: 5px 8px;
}
.btn-danger:hover { color: var(--red); border-color: rgba(239,68,68,.3); }

.stars { display: inline-flex; align-items: center; gap: 1px; padding: 0 4px; }
.star { cursor: pointer; color: var(--border); font-size: 17px; line-height: 1; transition: color .1s; }
.star:hover { color: #f5c518; }
.star.on { color: #f5c518; }

/* Unified action bar */
.card-actions {
  display: flex; align-items: center; gap: 7px; flex-wrap: wrap;
  padding-top: 12px; border-top: 1px solid var(--border);
}
.card-actions .spacer { flex: 1; }
.btn-icon { padding: 5px 9px; }
.btn-teal {
  background: rgba(20,184,166,.1); border-color: rgba(20,184,166,.35); color: #2dd4bf;
}
.btn-teal:hover { background: rgba(20,184,166,.2); border-color: #2dd4bf; }
.btn-pink {
  background: rgba(236,72,153,.1); border-color: rgba(236,72,153,.35); color: #f472b6;
}
.btn-pink:hover { background: rgba(236,72,153,.2); border-color: #f472b6; }
.pchip {
  font-size: 12px; font-weight: 600; padding: 5px 11px; border-radius: 5px;
  border: 1px solid rgba(34,197,94,.35); background: rgba(34,197,94,.08); color: var(--green);
}
.pchip a { color: var(--green); text-decoration: underline; margin-left: 3px; }
.pchip-click { cursor: pointer; }
.pchip-click:hover { background: rgba(34,197,94,.16); }

/* Posted list */
.posted-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 6px;
  margin-bottom: 6px;
  font-size: 13px;
}
.posted-name { flex: 1; color: var(--text); font-weight: 500; }
.posted-age  { font-size: 12px; color: var(--muted); flex-shrink: 0; }
.chip {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 20px;
  border: 1px solid;
  flex-shrink: 0;
}
.chip-done { border-color: rgba(34,197,94,.3); color: var(--green); background: rgba(34,197,94,.07); }
.chip-pend { border-color: var(--border); color: var(--muted); }

/* Sidebar */
.sb-section { margin-bottom: 28px; }
.sb-title {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 1.5px;
  text-transform: uppercase;
  color: var(--muted);
  margin-bottom: 14px;
}
.sb-title-row { display: flex; align-items: center; justify-content: space-between; }
.btn-mini { font-size: 10px; padding: 2px 8px; letter-spacing: .5px; }

/* Insights */
.insight-block { margin-bottom: 14px; }
.insight-lbl {
  font-size: 10px; color: var(--muted); text-transform: uppercase;
  letter-spacing: 1px; margin-bottom: 6px;
}
.insight-row {
  display: flex; align-items: center; gap: 8px;
  padding: 5px 0; font-size: 12px; border-bottom: 1px solid var(--border);
}
.insight-row:last-child { border-bottom: none; }
.insight-name { flex: 1; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.insight-num { color: var(--white); font-weight: 600; font-variant-numeric: tabular-nums; }
.insight-sub { color: var(--muted); font-size: 11px; }
.btn-stat {
  font-size: 10px; padding: 2px 7px; border-radius: 4px;
  background: transparent; border: 1px solid var(--border); color: var(--muted);
  cursor: pointer;
}
.btn-stat:hover { border-color: var(--blue); color: var(--blue); }
.stat {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 7px 0;
  border-bottom: 1px solid var(--border);
  font-size: 13px;
}
.stat:last-child { border-bottom: none; }
.stat-lbl { color: var(--muted); }
.stat-val { font-weight: 600; color: var(--white); }

.camp-item {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 9px 12px;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 6px;
  margin-bottom: 6px;
  font-size: 13px;
}
.camp-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--green); flex-shrink: 0; }
.camp-name { flex: 1; color: var(--text); font-weight: 500; }
.camp-rate { color: var(--amber); font-weight: 600; font-size: 12px; }

/* Toast */
#toast {
  position: fixed;
  bottom: 20px;
  right: 20px;
  background: var(--surface);
  border: 1px solid var(--border);
  color: var(--text);
  padding: 10px 16px;
  border-radius: 6px;
  font-size: 13px;
  z-index: 999;
  opacity: 0;
  transform: translateY(8px);
  transition: opacity .2s, transform .2s;
  pointer-events: none;
  max-width: 340px;
}
#toast.show  { opacity: 1; transform: none; }
/* Inline video player */
.vid-modal { display: none; position: fixed; inset: 0; background: rgba(0,0,0,.88); z-index: 1000; align-items: center; justify-content: center; }
.vid-modal.open { display: flex; }
.vid-modal video { max-height: 88vh; max-width: 90vw; border-radius: 8px; background: #000; box-shadow: 0 20px 60px rgba(0,0,0,.6); }
.vid-close { position: absolute; top: 16px; right: 24px; background: none; border: none; color: #fff; font-size: 32px; line-height: 1; cursor: pointer; opacity: .8; }
.vid-close:hover { opacity: 1; }
#toast.ok    { border-color: rgba(34,197,94,.4);  color: var(--green); }
#toast.err   { border-color: rgba(239,68,68,.4);  color: var(--red); }
#toast.info  { border-color: rgba(79,142,247,.4); color: var(--blue); }
</style>
</head>
<body>

<div id="hdr">
  <div class="logo">KICK <em>CLIPPER</em></div>
  <div id="daemon-badge">
    <div class="dot" id="dot"></div>
    <span id="daemon-txt">Loading...</span>
  </div>
  <div class="hdr-gap"></div>
  <button class="hdr-btn" id="undo-btn" onclick="undoReset()" style="display:none">Undo reset</button>
  <button class="hdr-btn hdr-btn-danger" onclick="resetAll()">Reset training</button>
  <div id="clock"></div>
</div>

<div id="layout">
  <div id="main">
    <div class="tabbar">
      <button class="tab active" id="tab-btn-queue"  onclick="switchTab('queue')">To review <span class="tab-count" id="q-count">0</span></button>
      <button class="tab"        id="tab-btn-rated"  onclick="switchTab('rated')">Rated <span class="tab-count" id="r-count">0</span></button>
      <button class="tab"        id="tab-btn-posted" onclick="switchTab('posted')">Posted <span class="tab-count" id="p-count">0</span></button>
    </div>
    <div class="tabpane" id="pane-queue"><div id="queue">Loading...</div></div>
    <div class="tabpane" id="pane-rated" style="display:none"><div id="rated"></div></div>
    <div class="tabpane" id="pane-posted" style="display:none"><div id="posted"></div></div>
  </div>

  <div id="sidebar">
    <div class="sb-section">
      <div class="sb-title">Status</div>
      <div class="stat"><span class="stat-lbl">Watching</span><span class="stat-val" id="s-watch">—</span></div>
      <div class="stat"><span class="stat-lbl">Live now</span><span class="stat-val" id="s-live">—</span></div>
      <div class="stat"><span class="stat-lbl">Clips this session</span><span class="stat-val" id="s-clips">—</span></div>
    </div>
    <div class="sb-section">
      <div class="sb-title">Active Campaigns</div>
      <div id="campaigns"><span style="color:var(--muted);font-size:13px">None</span></div>
    </div>
    <div class="sb-section">
      <div class="sb-title sb-title-row">
        <span>Performance</span>
        <button class="btn btn-ghost btn-mini" id="sync-btn" onclick="syncYouTube(this)">Sync YT</button>
      </div>
      <div id="insights"><span style="color:var(--muted);font-size:13px">No data yet</span></div>
    </div>
  </div>
</div>

<div class="vid-modal" id="vidModal" onclick="if(event.target===this)closeVideo()">
  <button class="vid-close" onclick="closeVideo()">&times;</button>
  <video id="vidPlayer" controls playsinline></video>
</div>

<div id="toast"></div>

<script>
var _d = null, _toastTimer, _previewSlug = null;

// Clock
function tickClock() {
  var n = new Date();
  var z = function(x) { return String(x).padStart(2, "0"); };
  document.getElementById("clock").textContent =
    z(n.getHours()) + ":" + z(n.getMinutes()) + ":" + z(n.getSeconds());
}
setInterval(tickClock, 1000);
tickClock();

// Toast
function toast(msg, type) {
  var el = document.getElementById("toast");
  el.textContent = msg;
  el.className = "show" + (type ? " " + type : "");
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(function() { el.className = ""; }, 3500);
}

// API
function api(path, method, body) {
  var opts = { method: method || "GET", headers: { "Content-Type": "application/json" } };
  if (body) opts.body = JSON.stringify(body);
  return fetch(path, opts).then(function(r) { return r.json(); });
}

// Helpers
function pStat(c, plat) {
  var st = (c.post_status || {})[plat];
  if (!st) return "pending";
  return typeof st === "string" ? st : (st.status || "pending");
}
function pUrl(c, plat) {
  var st = (c.post_status || {})[plat];
  return (st && typeof st === "object") ? (st.post_url || st.url || "") : "";
}
function getHype(c)    { return (c.video_specs || {}).hype_score || c.hype_score || 0; }
function getTier(c)    { return (c.video_specs || {}).hype_tier || 2; }
function isExplore(c)  { return !!(c.video_specs || {}).exploration; }
function getViewers(c) { return (c.video_specs || {}).viewer_count || c.viewer_count || 0; }
function getDur(c)     { return Math.round((c.video_specs || {}).tiktok_duration_seconds || c.clip_duration_seconds || 0); }

// Render queue
function clipCardHTML(c) {
  var slug    = c.slug;
  var tier    = getTier(c);
  var hype    = getHype(c);
  var viewers = getViewers(c);
  var dur     = getDur(c);
  var ytSt    = pStat(c, "youtube");
  var tkSt    = pStat(c, "tiktok");
  var ytDone  = ytSt === "posted";
  var tkDone  = tkSt === "posted";
  var ytUrl   = pUrl(c, "youtube");

  var cat     = (c.game_tag || "").toLowerCase();
  var onNiche = !_d || !_d.primary_niche || cat === _d.primary_niche;

  var h = "<div class=\"card" + (onNiche ? "" : " card-offniche") + "\">";

  var explore = isExplore(c);
  h += "<div class=\"card-top\">";
  h += "<span class=\"streamer\">" + (c.streamer || slug).toUpperCase() + "</span>";
  if (_d && _d.primary_niche) {
    h += onNiche
      ? "<span class=\"niche-on\">" + cat.toUpperCase() + " &middot; POST</span>"
      : "<span class=\"niche-off\">" + (cat || "other") + " &middot; off-niche</span>";
  }
  if (explore) h += "<span class=\"tier badge-explore\">EXPLORE</span>";
  h += "<span class=\"tier t" + tier + "\">T" + tier + "</span>";
  h += "<span class=\"card-age\">" + (c._age_str || "?") + "</span>";
  h += "</div>";

  var meta = [];
  if (hype) meta.push("Hype " + (typeof hype === "number" ? hype.toFixed(1) : hype));
  if (viewers) meta.push(viewers.toLocaleString() + " viewers");
  if (dur) meta.push(dur + "s clip");
  if (meta.length) h += "<div class=\"card-meta\">" + meta.join(" &nbsp;&middot;&nbsp; ") + "</div>";

  var igDone = pStat(c, "instagram") === "posted";

  // Single action bar: review on the left, platforms in the middle, utilities right
  var rv = (typeof c.manual_rating === "number") ? c.manual_rating : 0;
  h += "<div class=\"card-actions\">";

  h += "<button class=\"btn btn-ghost\" onclick=\"previewClip('" + slug + "')\">&#9654; Preview</button>";
  h += "<span class=\"stars\" title=\"Rate 1 (weak) to 5 (great) — trains the bot\">";
  for (var sN = 1; sN <= 5; sN++) {
    h += "<span class=\"star" + (sN <= rv ? " on" : "") + "\" onclick=\"rateClip('" + slug + "'," + sN + ")\">&#9733;</span>";
  }
  h += "</span>";

  h += "<div class=\"spacer\"></div>";

  // YouTube — true one-click upload via the API
  if (ytDone) {
    h += "<span class=\"pchip\">&#10003; YouTube" + (ytUrl ? " <a href=\"" + ytUrl + "\" target=\"_blank\">view</a>" : "") + "</span>";
  } else {
    h += "<button class=\"btn btn-blue\" onclick=\"uploadYouTube('" + slug + "', this)\">&#8679; YouTube</button>";
  }

  // TikTok / Instagram — click 1: caption copied + file opened, click 2: confirm posted
  if (tkDone) {
    h += "<span class=\"pchip pchip-click\" onclick=\"addMetric('" + slug + "','tiktok')\" title=\"Click to log TikTok view count (earnings)\">&#10003; TikTok</span>";
  } else {
    h += "<button class=\"btn btn-teal\" onclick=\"prepPost('" + slug + "','tiktok',this)\">&#9998; TikTok</button>";
  }
  if (igDone) {
    h += "<span class=\"pchip pchip-click\" onclick=\"addMetric('" + slug + "','instagram')\" title=\"Click to log Instagram view count (earnings)\">&#10003; Instagram</span>";
  } else {
    h += "<button class=\"btn btn-pink\" onclick=\"prepPost('" + slug + "','instagram',this)\">&#9998; Instagram</button>";
  }

  h += "<button class=\"btn btn-ghost btn-icon\" onclick=\"openFolder('" + slug + "')\" title=\"Open clip folder\">&#128193;</button>";
  h += "<button class=\"btn btn-danger btn-icon\" onclick=\"archiveClip('" + slug + "')\" title=\"Reject — trains the bot that this was a weak moment\">&#128465;</button>";
  h += "</div>";

  h += "</div>";
  return h;
}

// TikTok / Instagram assist flow: first click preps everything (caption on the clipboard,
// clip folder opened so you can drag tiktok_cut.mp4 into the uploader), the button then
// becomes a confirm. Second click marks it posted and the clip moves to the Posted tab.
function prepPost(slug, platform, btn) {
  var label = platform === "tiktok" ? "TikTok" : "Instagram";
  api("/api/clips/" + slug + "/caption").then(function(r) {
    if (r.ok && navigator.clipboard) navigator.clipboard.writeText(r.caption).catch(function(){});
  });
  api("/api/clips/" + slug + "/folder", "POST");
  toast("Caption copied + folder opened. Post tiktok_cut.mp4 to " + label + ", then click the green confirm.", "info");
  btn.textContent = "✓ Posted to " + label + "?";
  btn.className = "btn btn-green";
  btn.onclick = function() { markPosted(slug, platform, btn); };
}

function renderClipList(clips, elId, emptyMsg) {
  var el = document.getElementById(elId);
  if (!clips.length) { el.innerHTML = "<div class=\"empty\">" + emptyMsg + "</div>"; return; }
  var h = "";
  clips.forEach(function(c) { h += clipCardHTML(c); });
  el.innerHTML = h;
}

function switchTab(name) {
  ["queue", "rated", "posted"].forEach(function(t) {
    document.getElementById("pane-" + t).style.display = (t === name) ? "" : "none";
    document.getElementById("tab-btn-" + t).className = "tab" + (t === name ? " active" : "");
  });
}

// Render posted
function renderPosted(posted) {
  document.getElementById("p-count").textContent = posted.length;
  if (!posted.length) {
    document.getElementById("posted").innerHTML =
      "<div class=\"empty\" style=\"padding:16px\">No clips posted yet.</div>";
    return;
  }
  var h = "";
  posted.slice(0, 20).forEach(function(c) {
    var ytDone = pStat(c, "youtube") === "posted";
    var tkDone = pStat(c, "tiktok")  === "posted";
    h += "<div class=\"posted-row\">";
    h += "<span class=\"posted-name\">" + (c.streamer || c.slug || "?").toUpperCase() + "</span>";
    h += "<span class=\"chip " + (ytDone ? "chip-done" : "chip-pend") + "\">YouTube</span>";
    h += "<span class=\"chip " + (tkDone ? "chip-done" : "chip-pend") + "\">TikTok</span>";
    h += "<button class=\"btn-stat\" onclick=\"addMetric('" + c.slug + "','tiktok')\" title=\"Enter TikTok views\">+TT</button>";
    h += "<button class=\"btn-stat\" onclick=\"addMetric('" + c.slug + "','instagram')\" title=\"Enter Instagram views\">+IG</button>";
    h += "<span class=\"posted-age\">" + (c._age_str || "") + "</span>";
    h += "</div>";
  });
  document.getElementById("posted").innerHTML = h;
}

// Render sidebar
function renderSidebar(d) {
  var daemon = d.daemon || {};
  var live   = (daemon.live_count || 0) > 0;

  document.getElementById("dot").className = "dot" + (live ? " live pulse" : "");
  document.getElementById("daemon-txt").textContent = daemon.watchlist_size
    ? (daemon.live_count || 0) + " live / " + daemon.watchlist_size + " watching"
      + (daemon.total_clips_session ? " \xb7 " + daemon.total_clips_session + " clips" : "")
    : "Daemon not running";

  document.getElementById("s-watch").textContent = daemon.watchlist_size || "0";
  document.getElementById("s-live").textContent  = daemon.live_count || "0";
  document.getElementById("s-clips").textContent = daemon.total_clips_session || "0";

  var camps = d.campaigns || [];
  var ch = "";
  camps.forEach(function(c) {
    ch += "<div class=\"camp-item\">";
    ch += "<span class=\"camp-dot\"></span>";
    ch += "<span class=\"camp-name\">" + c.channel.toUpperCase() + "</span>";
    ch += "<span class=\"camp-rate\">" + (c.rate > 0 ? "$" + c.rate + "/1K" : "organic") + "</span>";
    ch += "</div>";
  });
  document.getElementById("campaigns").innerHTML = ch ||
    "<span style=\"color:var(--muted);font-size:13px\">No active campaigns</span>";
}

// Actions
function uploadYouTube(slug, btn) {
  btn.disabled = true;
  btn.textContent = "Uploading...";
  api("/api/clips/" + slug + "/upload_youtube", "POST")
    .then(function(r) {
      if (r.ok) {
        toast("✓ Uploaded to YouTube — moved to Posted tab", "ok");
        refresh();
      } else if (r.queued) {
        btn.textContent = "Queued";
        toast(r.error, "info");
      } else {
        btn.disabled = false;
        btn.textContent = "⇧ YouTube";
        toast(r.error || "Upload failed", "err");
      }
    })
    .catch(function() {
      btn.disabled = false;
      btn.textContent = "Upload to YouTube";
      toast("Network error", "err");
    });
}

function markPosted(slug, platform, btn) {
  btn.disabled = true;
  api("/api/clips/" + slug + "/mark", "POST", { platform: platform })
    .then(function(r) {
      if (r.ok) {
        var label = platform === "tiktok" ? "TikTok" : "Instagram";
        toast("✓ " + label + " posted — moved to Posted tab", "ok");
        refresh();
      } else {
        btn.disabled = false;
        toast(r.error || "Error", "err");
      }
    });
}

function archiveClip(slug) {
  if (!confirm("Remove this clip from the queue?")) return;
  api("/api/clips/" + slug + "/archive", "POST").then(function(r) {
    if (r.ok) { toast("Clip removed", ""); refresh(); }
    else toast(r.error || "Error", "err");
  });
}

function copyCaption(slug) {
  api("/api/clips/" + slug + "/caption").then(function(r) {
    if (r.ok && navigator.clipboard) {
      navigator.clipboard.writeText(r.caption).then(function() { toast("Caption copied", "ok"); });
    } else {
      toast("Clipboard not available", "err");
    }
  });
}

function openFolder(slug) {
  api("/api/clips/" + slug + "/folder", "POST").then(function(r) {
    if (!r.ok) toast(r.error || "Could not open folder", "err");
  });
}

function previewClip(slug) {
  _previewSlug = slug;   // 1-5 keys now rate this clip
  var v = document.getElementById("vidPlayer");
  v.src = "/api/clips/" + slug + "/video?t=" + Date.now();
  document.getElementById("vidModal").classList.add("open");
  v.play().catch(function() {});
}
function closeVideo() {
  var v = document.getElementById("vidPlayer");
  v.pause();
  v.removeAttribute("src");
  v.load();
  document.getElementById("vidModal").classList.remove("open");
  _previewSlug = null;
}
function rateClip(slug, rating) {
  var cur = null;
  (_d && _d.clips || []).forEach(function(c) { if (c.slug === slug) cur = c.manual_rating; });
  var newR = (cur === rating) ? null : rating;   // click the same star again to clear
  api("/api/clips/" + slug + "/rate", "POST", { rating: newR }).then(function(r) {
    if (r.ok) {
      toast(newR ? ("Rated " + newR + "★") : "Rating cleared", "ok");
      refresh();
      loadInsights();
    } else toast(r.error || "Error", "err");
  });
}
document.addEventListener("keydown", function(e) {
  if (e.key === "Escape") { closeVideo(); return; }
  if (_previewSlug && e.key >= "1" && e.key <= "5") {   // rate the previewed clip
    rateClip(_previewSlug, parseInt(e.key, 10));
  }
});

// Performance feedback
function addMetric(slug, platform) {
  var label = platform === "tiktok" ? "TikTok" : "Instagram";
  var v = prompt("Enter " + label + " view count for this clip:");
  if (v === null) return;
  var views = parseInt(String(v).replace(/[^0-9]/g, ""), 10);
  if (isNaN(views)) { toast("Enter a number", "err"); return; }
  api("/api/clips/" + slug + "/metrics", "POST", { platform: platform, views: views })
    .then(function(r) {
      if (r.ok) { toast(label + " stats saved", "ok"); loadInsights(); }
      else toast(r.error || "Error", "err");
    });
}

function syncYouTube(btn) {
  btn.disabled = true;
  btn.textContent = "Syncing...";
  api("/api/sync_youtube", "POST").then(function(r) {
    btn.disabled = false;
    btn.textContent = "Sync YT";
    if (r.ok) { toast("Synced " + (r.updated || 0) + " clips from YouTube", "ok"); loadInsights(); }
    else toast(r.error || "Sync failed", "err");
  }).catch(function() {
    btn.disabled = false;
    btn.textContent = "Sync YT";
    toast("Sync error", "err");
  });
}

function renderInsights(d) {
  var el = document.getElementById("insights");
  var h = "";

  // Training panel — how the bot's learning is going (shows before any YouTube data)
  if (d && d.training) {
    var t = d.training;
    var barTxt = (t.quality_bar != null)
      ? "hype &ge; " + t.quality_bar
      : (t.n_rated + "/8 rated to activate");
    h += "<div class=\"insight-block\"><div class=\"insight-lbl\">Training</div>";
    h += "<div class=\"insight-row\"><span class=\"insight-name\">Clips rated</span><span class=\"insight-num\">" + t.n_rated + "</span></div>";
    h += "<div class=\"insight-row\"><span class=\"insight-name\">Avg rating</span><span class=\"insight-num\">" + (t.avg_rating || 0) + "&#9733;</span></div>";
    h += "<div class=\"insight-row\"><span class=\"insight-name\">Quality bar</span><span class=\"insight-num\">" + barTxt + "</span></div>";
    var per = t.per_streamer || {};
    Object.keys(per).forEach(function(s) {
      h += "<div class=\"insight-row\"><span class=\"insight-name\">&nbsp;&nbsp;" + s.toUpperCase() +
           " bar</span><span class=\"insight-num\">hype &ge; " + per[s] + "</span></div>";
    });
    h += "</div>";
  }

  if (!d || !d.total_clips) {
    el.innerHTML = h || "<span style=\"color:var(--muted);font-size:13px\">No clips yet</span>";
    return;
  }

  if (d.top_views && d.top_views.length) {
    h += "<div class=\"insight-block\"><div class=\"insight-lbl\">Top by views</div>";
    d.top_views.forEach(function(c) {
      h += "<div class=\"insight-row\"><span class=\"insight-name\">" + (c.streamer || "?").toUpperCase() +
           "<span class=\"insight-sub\"> &middot; " + (c.moment_type || "") + "</span></span>" +
           "<span class=\"insight-num\">" + (c.views || 0).toLocaleString() + "</span></div>";
    });
    h += "</div>";
  }

  if (d.by_moment_type && d.by_moment_type.length) {
    h += "<div class=\"insight-block\"><div class=\"insight-lbl\">By moment type (avg views)</div>";
    d.by_moment_type.slice(0, 5).forEach(function(g) {
      h += "<div class=\"insight-row\"><span class=\"insight-name\">" + (g.key || "?") +
           "<span class=\"insight-sub\"> &middot; " + g.clips + "</span></span>" +
           "<span class=\"insight-num\">" + Math.round(g.avg_views).toLocaleString() + "</span></div>";
    });
    h += "</div>";
  }

  if (d.by_streamer && d.by_streamer.length) {
    h += "<div class=\"insight-block\"><div class=\"insight-lbl\">By streamer (avg views)</div>";
    d.by_streamer.slice(0, 5).forEach(function(g) {
      h += "<div class=\"insight-row\"><span class=\"insight-name\">" + (g.key || "?").toUpperCase() +
           "<span class=\"insight-sub\"> &middot; " + g.clips + "</span></span>" +
           "<span class=\"insight-num\">" + Math.round(g.avg_views).toLocaleString() + "</span></div>";
    });
    h += "</div>";
  }

  el.innerHTML = h || "<span style=\"color:var(--muted);font-size:13px\">No data yet</span>";
}

function loadInsights() {
  api("/api/insights").then(function(r) {
    if (r.ok) renderInsights(r.data);
  }).catch(function() {});
}

// Refresh
function refresh() {
  api("/api/data").then(function(d) {
    _d = d;
    var clips = d.clips || [];
    // Unrated clips go in the review tab; rated ones move to the Rated tab.
    var unrated = clips.filter(function(c) { return typeof c.manual_rating !== "number"; });
    var rated   = clips.filter(function(c) { return typeof c.manual_rating === "number"; });
    renderClipList(unrated, "queue", "Nothing to review. Clips appear here as the bot clips.");
    renderClipList(rated, "rated", "Clips you rate move here. Rate them in the review tab.");
    var posted = d.posted || [];
    renderClipList(posted, "posted", "Clips you post move here automatically.");
    document.getElementById("q-count").textContent = unrated.length;
    document.getElementById("r-count").textContent = rated.length;
    document.getElementById("p-count").textContent = posted.length;
    document.getElementById("undo-btn").style.display = d.can_undo ? "" : "none";
    renderSidebar(d);
  }).catch(function() {
    document.getElementById("daemon-txt").textContent = "Connection error";
  });
}

function resetAll() {
  if (!confirm("Reset ALL training and clips from scratch?\n\nThis wipes the queue, ratings, and everything the bot has learned. You can Undo it right after.")) return;
  api("/api/reset", "POST").then(function(r) {
    if (r.ok) { toast("Reset done — starting fresh. Undo available.", "ok"); refresh(); loadInsights(); }
    else toast(r.error || "Reset failed", "err");
  });
}
function undoReset() {
  api("/api/undo_reset", "POST").then(function(r) {
    if (r.ok) { toast("Reset undone — everything restored.", "ok"); refresh(); loadInsights(); }
    else toast(r.error || "Nothing to undo", "err");
  });
}

// SSE for real-time updates
function connectSSE() {
  var es = new EventSource("/api/stream");
  es.onmessage = function(e) { if (e.data === "update") refresh(); };
  es.onerror   = function()  { setTimeout(connectSSE, 5000); };
}

refresh();
setInterval(refresh, 15000);
loadInsights();
setInterval(loadInsights, 60000);
connectSSE();
</script>
</body>
</html>'''


# ── Entry point ───────────────────────────────────────────────────────────────

def _open_browser():
    time.sleep(1.3)
    webbrowser.open(f"http://localhost:{PORT}")

if __name__ == "__main__":
    try:
        from runtime_log import setup_logging
        setup_logging("dashboard")
    except Exception:
        pass
    for d in [QUEUE_DIR, POSTED_DIR, ARCHIVED_DIR, Path("status")]:
        d.mkdir(parents=True, exist_ok=True)

    # Start YouTube upload queue worker so queued clips auto-upload when a slot opens
    try:
        from youtube_uploader import start_queue_worker
        start_queue_worker()
    except Exception as e:
        print(f"[Dashboard] YouTube queue worker not started: {e}")

    threading.Thread(target=_open_browser, daemon=True).start()
    print(
        "\n"
        "  Kick Clipper — Dashboard\n"
        f"  http://localhost:{PORT}\n"
        "  Ctrl+C to stop\n"
    )
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
